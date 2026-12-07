// SPDX-License-Identifier: MPL-2.0
//
// Extracted from: asterinas/asterinas @ 6b1ee83
// Target function: `PageCache::resize` in `kernel/core/src/vm/page_cache/mod.rs` (L252-L289)
// Below includes the exact target function, its input/struct types, and the direct
// internal helper implementations it invokes (from `page_cache/mod.rs` and `page_cache/vmo/mod.rs`).

use alloc::sync::{Arc, Weak};
use core::{
    ops::Range,
    sync::atomic::{AtomicIsize, AtomicUsize, Ordering},
};

// ============================================================================
// 1. 相关类型定义（补全自 kernel/core/src/vm/page_cache/ 及依赖模块）
// ============================================================================

pub const PAGE_SIZE: usize = 4096;

/// 内核统一结果类型（原定义在 `crate::error::Result`）。
pub type Result<T> = core::result::Result<T, Error>;

/// 内核错误类型（如 `Errno::ENOMEM`、`Errno::EINVAL`、`Errno::EIO` 等）。
pub struct Error { /* ... */ }

/// 页缓存抽象（原位置：`kernel/core/src/vm/page_cache/mod.rs:L164`）。
#[derive(Debug)]
pub(crate) struct PageCache(Arc<Vmo>);

/// 底层虚拟内存对象（原位置：`kernel/core/src/vm/page_cache/vmo/mod.rs:L116-L142`）。
pub struct Vmo {
    /// 磁盘/远程存储后端（匿名页缓存为 `None`）。
    pub(super) backend: Option<Weak<dyn PageCacheBackend>>,
    /// VMO 标志位（如 `RESIZABLE`、`CONTIGUOUS`、`DMA`）。
    pub(super) flags: VmoFlags,
    /// 按页索引存储的缓存页稀疏数组。
    pub(super) pages: XArray<CachePage>,
    /// 页对齐的 VMO 容量（字节）。
    pub(super) size: AtomicUsize,
    /// 可写映射计数状态（主要用于 memfd）。
    pub(super) writable_mapping_status: WritableMappingStatus,
    /// 反向映射表（用于截断/驱逐时同步清理页表）。
    pub(super) rmap: Mutex<Rmap>,
}

/// VMO 标志位（原位置：`kernel/core/src/vm/page_cache/vmo/mod.rs:L158-L170`）。
bitflags! {
    #[derive(Clone, Copy, Debug)]
    pub(crate) struct VmoFlags: u32 {
        const RESIZABLE  = 1 << 0;
        const CONTIGUOUS = 1 << 1;
        const DMA        = 1 << 2;
    }
}

/// 带后端存储的 VMO 视图（原位置：`kernel/core/src/vm/page_cache/vmo/mod.rs:L841-L844`）。
pub(crate) struct BackedVmo<'a> {
    vmo: &'a Vmo,
    backend: Arc<dyn PageCacheBackend>,
}

/// 存储后端接口（原位置：`kernel/core/src/vm/page_cache/mod.rs:L374-L436`）。
pub(crate) trait PageCacheBackend: Sync + Send {
    fn read_page_async(
        &self,
        idx: usize,
        locked_page: LockedCachePage,
        io_batch: &mut IoBatch,
    ) -> Result<()>;

    fn write_page_async(
        &self,
        idx: usize,
        locked_page: LockedCachePage,
        io_batch: &mut IoBatch,
    ) -> Result<()>;
}

// 其余辅助类型占位（与 resize 逻辑直接相关但无需展开完整实现）
pub(crate) struct CachePage;
pub(crate) struct LockedCachePage;
pub(crate) struct XArray<T>(core::marker::PhantomData<T>);
pub(crate) struct LockedXArray<'a, T>(core::marker::PhantomData<&'a T>);
pub(crate) struct Rmap;
pub(crate) struct Mutex<T>(core::marker::PhantomData<T>);
pub(crate) struct MutexGuard<'a, T>(core::marker::PhantomData<&'a T>);
pub(crate) struct IoBatch;
pub(crate) struct WritableMappingStatus(AtomicIsize);
pub(crate) struct VmReader;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum CommitMode {
    Read,
    Overwrite,
}

// ============================================================================
// 2. 目标函数：`PageCache::resize`
//    原位置：kernel/core/src/vm/page_cache/mod.rs (L252-L289)
// ============================================================================

impl PageCache {
    pub(crate) fn resize(&mut self, new_file_size: usize, old_file_size: usize) -> Result<()> {
        let vmo = &self.0;
        assert!(vmo.flags.contains(VmoFlags::RESIZABLE));

        if new_file_size < old_file_size && !new_file_size.is_multiple_of(PAGE_SIZE) {
            let fill_zero_end = old_file_size.min(new_file_size.align_up(PAGE_SIZE));
            self.fill_zeros(new_file_size..fill_zero_end)?;
        } else if new_file_size > old_file_size && !old_file_size.is_multiple_of(PAGE_SIZE) {
            let fill_zero_end = new_file_size.min(old_file_size.align_up(PAGE_SIZE));
            self.fill_zeros(old_file_size..fill_zero_end)?;
        }

        let rmap = if new_file_size < old_file_size {
            Some(vmo.rmap.lock())
        } else {
            None
        };

        let new_cache_size = new_file_size.align_up(PAGE_SIZE);
        let locked_pages = vmo.pages.lock();
        let old_cache_size = vmo.size();
        if new_cache_size == old_cache_size {
            return Ok(());
        }

        vmo.size.store(new_cache_size, Ordering::Release);

        if let Some(locked_rmap) = rmap {
            let decommit_range = new_cache_size..old_cache_size;
            if let Some(backed_vmo) = vmo.as_backed_vmo() {
                backed_vmo.decommit_pages(locked_rmap, locked_pages, &decommit_range)?;
            } else {
                vmo.decommit_anon_pages(locked_rmap, locked_pages, decommit_range)?;
            }
        }

        Ok(())
    }

    // ------------------------------------------------------------------------
    // 3. `resize` 直接调用的内部关键实现（便于查看 `fill_zeros` 的分配/I/O 与报错路径）
    // ------------------------------------------------------------------------

    // 原位置：kernel/core/src/vm/page_cache/mod.rs (L344-L346)
    pub(crate) fn fill_zeros(&self, range: Range<usize>) -> Result<()> {
        self.0.fill_zeros(range)
    }
}

impl Vmo {
    // 原位置：kernel/core/src/vm/page_cache/vmo/mod.rs (L459-L461)
    pub(crate) fn size(&self) -> usize {
        self.size.load(Ordering::Acquire)
    }

    // 原位置：kernel/core/src/vm/page_cache/vmo/mod.rs (L516-L522)
    pub(super) fn as_backed_vmo(&self) -> Option<BackedVmo<'_>> {
        self.backend.as_ref().and_then(|weak_backend| {
            weak_backend
                .upgrade()
                .map(|backend| BackedVmo { vmo: self, backend })
        })
    }

    // 原位置：kernel/core/src/vm/page_cache/vmo/mod.rs (L646-L667)
    pub(super) fn fill_zeros(&self, range: Range<usize>) -> Result<()> {
        if range.is_empty() {
            return Ok(());
        }
        if range.end > self.size() {
            return Err(errno!(EINVAL, "the range to fill exceeds the VMO size"));
        }

        static ZERO_PAGE: [u8; PAGE_SIZE] = [0; PAGE_SIZE];

        let mut current_offset = range.start;
        while current_offset < range.end {
            let page_remaining = PAGE_SIZE - current_offset % PAGE_SIZE;
            let write_len = (range.end - current_offset).min(page_remaining);
            let mut reader = VmReader::from(&ZERO_PAGE[..write_len]).to_fallible();

            // `self.write` 在目标页未缓存时会调用 `commit_on_internal`：
            // - 匿名 VMO：`CachePage::alloc_zero()?`（主动分配物理页帧，可能返回 ENOMEM）
            // - 后端 VMO：`CachePage::alloc_uninit()?` + `self.backend.read_page(page_idx, ...)?`
            //   （主动分配物理页帧并同步向存储后端读页，可能返回 ENOMEM / EIO 等错误）
            self.write(current_offset, &mut reader)?;
            current_offset += write_len;
        }

        Ok(())
    }

    // 原位置：kernel/core/src/vm/page_cache/vmo/mod.rs (L311-L325)
    fn commit_on_anonymous(&self, page_idx: usize) -> Result<CachePage> {
        let mut locked_pages = self.pages.lock();
        if page_idx >= self.size().div_ceil(PAGE_SIZE) {
            return Err(errno!(EINVAL, "the offset is outside the VMO"));
        }

        let mut cursor = locked_pages.cursor_mut(page_idx as u64);
        if let Some(page) = cursor.load() {
            return Ok(page.clone());
        }

        let new_page = CachePage::alloc_zero()?;
        cursor.store(new_page.clone());
        Ok(new_page)
    }

    // 原位置：kernel/core/src/vm/page_cache/vmo/mod.rs (L484-L511)
    pub(super) fn decommit_anon_pages(
        &self,
        mut locked_rmap: MutexGuard<Rmap>,
        mut locked_pages: LockedXArray<CachePage>,
        range: Range<usize>,
    ) -> Result<()> {
        // 从 XArray 移除页并通过 rmap.unmap 清理页表...
        Ok(())
    }
}

impl BackedVmo<'_> {
    // 原位置：kernel/core/src/vm/page_cache/vmo/mod.rs (L1048-L1081)
    fn commit_on_internal(&self, page_idx: usize, commit_mode: CommitMode) -> Result<CachePage> {
        let mut locked_pages = self.pages.lock();
        if page_idx >= self.size().div_ceil(PAGE_SIZE) {
            return Err(errno!(EINVAL, "the offset is outside the VMO"));
        }

        let mut cursor = locked_pages.cursor_mut(page_idx as u64);

        if let Some(page) = cursor.load() {
            let page = page.clone();
            drop(locked_pages);

            if !commit_mode.skips_backend_read() {
                page.ensure_init(|locked_page| self.backend.read_page(page_idx, locked_page))?;
                return Ok(page);
            }

            return Ok(page);
        };

        // 主动分配新缓存页，非整页覆盖时立即发起同步后端读 I/O
        let uninit_page = CachePage::alloc_uninit()?;
        cursor.store(uninit_page.clone());
        drop(locked_pages);

        if commit_mode.skips_backend_read() {
            Ok(uninit_page)
        } else {
            uninit_page.ensure_init(|locked_page| self.backend.read_page(page_idx, locked_page))?;
            Ok(uninit_page)
        }
    }

    // 原位置：kernel/core/src/vm/page_cache/vmo/mod.rs (L1017-L1045)
    pub(super) fn decommit_pages(
        &self,
        mut locked_rmap: MutexGuard<Rmap>,
        locked_pages: LockedXArray<CachePage>,
        range: &Range<usize>,
    ) -> Result<()> {
        // 移除被截断页、unmap 页表、等待进行中的写回完成...
        Ok(())
    }
}
