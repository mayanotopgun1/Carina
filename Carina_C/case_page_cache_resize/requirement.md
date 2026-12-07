# 函数需求：`PageCache::resize`

- **来源仓库**：`asterinas/asterinas` @ `6b1ee83`
- **源码位置**：`kernel/core/src/vm/page_cache/mod.rs`（L195–L289）
- **函数签名**：`pub(crate) fn resize(&mut self, new_file_size: usize, old_file_size: usize) -> Result<()>`

---

## 一、中文需求说明

调整页缓存（`PageCache`）的容量，使其覆盖新的文件大小 `new_file_size`：

1. **容量对齐**：底层页缓存容量向上取整到页大小（`PAGE_SIZE`，4096 字节）边界。
2. **截断（缩小文件，`new_file_size < old_file_size`）**：
   - 完全落在被截断范围内的整页将被解除提交并释放（decommit）。
   - 被部分截断的尾页（即包含新边界的那一页），只把被截断丢弃的部分填充为 0；`old_file_size` 用于确定原先有效数据的边界，确保只清零被丢弃的范围。
   - **允许返回错误**：因为缩小可能涉及对已有页填零或解除提交，因此可能失败并返回 `Err`。
3. **扩容（扩大文件，`new_file_size > old_file_size`）**：
   - **不主动分配页，且绝不返回错误**：扩容页缓存不会预先/主动分配物理页帧，因此**不可能返回错误（`Err`）**。
4. **大小同步顺序要求（调用方契约）**：
   - 扩容文件时：文件系统先更新逻辑文件大小，再增大 `Vmo::size`。
   - 截断文件时：先缩小 `Vmo::size`，再减小逻辑文件大小。
   - `old_file_size` 必须是在同一临界区内捕获的调整前逻辑文件大小。

---

## 二、原始文档注释（原文摘录）

```rust
/// Resizes the page-cache capacity to cover a new file size.
///
/// `new_file_size` is the post-resize file size requested by the filesystem.
/// The underlying cache capacity is rounded up to page boundaries. If the
/// new size is smaller than the current size, pages that fall entirely
/// within the truncated range will be decommitted (freed). For the page
/// that is only partially truncated (i.e., the page containing the new
/// boundary), the truncated portion will be filled with zeros instead.
///
/// The `old_file_size` must be the file length before this resize. It is
/// used to determine the boundary of previously valid data so that only the
/// discarded range within a partially truncated tail page is zero-filled.
///
/// Extending the page cache does not eagerly allocate pages and therefore
/// cannot return an error. Shrinking may fail because it can zero-fill or
/// decommit existing pages.
///
/// # Size Synchronization
///
/// `PageCache::resize` only updates the page-aligned [`Vmo`] capacity. The
/// filesystem must keep that capacity synchronized with its own file size
/// under the same inode- or file-level lock that excludes conflicting
/// buffered I/O and resizing.
///
/// The required ordering is:
///
/// - When extending a file, update the file size before increasing
///   [`Vmo::size`] so subsequent reads can observe the new range.
/// - When truncating a file, shrink [`Vmo::size`] before decreasing the
///   file size so reads beyond the new EOF cannot observe stale cached
///   pages.
///
/// Accordingly, `old_file_size` must be the pre-resize file size captured
/// inside that resize critical section.
```
