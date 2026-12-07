# 审查记录：`kernel/core/src/vm/page_cache/` 函数级需求—实现不一致

- **目标仓库与基线**：`asterinas/asterinas` @ `6b1ee83`
- **已审范围**（全部读完，非测试代码约 2,645 行）：
  - `kernel/core/src/vm/page_cache/cache_page.rs`
  - `kernel/core/src/vm/page_cache/mod.rs`
  - `kernel/core/src/vm/page_cache/vmo/options.rs`
  - `kernel/core/src/vm/page_cache/vmo/mod.rs`
- **筛选标准**：严格单函数级 + 函数自身有明确文档 + 真实存在且在当前代码路径下可触发（宁缺毋滥）。

---

## 确认符合全部标准的发现（1 个）

### 1. `PageCache::resize`（[page_cache/mod.rs:L195-L289](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/vm/page_cache/mod.rs#L195-L289)）

- **需求**（该函数自身 `///` 文档注释，[L208-L210](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/vm/page_cache/mod.rs#L208-L210)）：
  > `Extending the page cache does not eagerly allocate pages and therefore cannot return an error. Shrinking may fail because it can zero-fill or decommit existing pages.`
  >
  > 明确承诺：**扩容（`new_file_size > old_file_size`）不会主动分配页，因此不可能返回错误。**

- **实现**（该函数自身函数体，[L259-L262](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/vm/page_cache/mod.rs#L259-L262)）：
  ```rust
  } else if new_file_size > old_file_size && !old_file_size.is_multiple_of(PAGE_SIZE) {
      let fill_zero_end = new_file_size.min(old_file_size.align_up(PAGE_SIZE));
      self.fill_zeros(old_file_size..fill_zero_end)?;
  }
  ```
  当扩容且原文件大小 `old_file_size` 不是页对齐（4096 字节整数倍）时，函数直接调用 `self.fill_zeros(...)` → `Vmo::write` → 主动分配物理页帧（可能 `ENOMEM`），且对有后端的文件系统会同步发起后端读 I/O（`backend.read_page`，可能 `EIO` 或其他后端错误），并通过 `?` 返回 `Err`。

- **不一致的点 & 真实触发后果**：
  1. 函数明确承诺扩容不主动分配页且绝不返回错误，但实现在扩容非页对齐文件时既主动分配页、又做同步读盘、还会返回 `Err`。
  2. **真实调用方已经踩坑（直接导致内核 Panic）**：[virtiofs/inode/ops.rs:L144-L150](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/fs/fs_impls/virtiofs/inode/ops.rs#L144-L150) 信任了这份文档承诺，在扩容写文件时直接写了：
     ```rust
     if requested_end > old_size {
         self.set_size(requested_end);
         page_cache
             .resize(requested_end, old_size)
             .expect("expanding the page cache should not fail");
     }
     ```
     当在 `virtiofs` 上对一个大小非 4096 整数倍（如 100 字节）且尾页尚未缓存的文件做追加写入时，`resize` 会调用 `fill_zeros` 触发页分配和后端 FUSE 读 I/O；只要读 I/O 出错或内存不足，`resize` 返回 `Err`，调用方的 `.expect(...)` 会**直接触发内核 Panic**。

---

## 复核后未计入主结论的潜在问题（当前难以直接触发，仅留档备忘）

1. **`Vmo::write_pages_with_backend`（[vmo/mod.rs:L726-L735](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/vm/page_cache/vmo/mod.rs#L726-L735)）**：批量写遇到被驱逐页时写了 `next_idx = idx; continue;` 而非 `break;`，导致后续页错写前页数据并消耗 `reader`。这是真实逻辑 Bug，但目前所有文件系统的 `evict`/`invalidate` 均持有互斥锁，内存压力异步驱逐尚未实现，暂无法在现行代码路径触发。
2. **`committed_pages_if_continuous`（[vmo/options.rs:L126-L145](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/vm/page_cache/vmo/options.rs#L126-L145)）**：`VmoFlags::CONTIGUOUS` 预分配页使用了 `CachePageMeta::default()`（状态为 `PageState::Uninit` 而非匿名页应有的 `UpToDate`），若被映射到页表缺页会 Panic/死循环；但目前内核生产代码中无 `VmoFlags::CONTIGUOUS` 调用方（仅单元测试用到）。
3. **`BackedVmo::decommit_pages`（[vmo/mod.rs:L1012-L1045](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/vm/page_cache/vmo/mod.rs#L1012-L1045)）**：注释说先等 writeback 结束再从 `XArray` 移除，实际先从 `XArray` 移除再等待（避免持锁等待），属无害注释误差。
