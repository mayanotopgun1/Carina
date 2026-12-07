# Pilot 审查报告：`kernel/core/src/vm/vmar/` 函数级需求—实现不一致

- **目标仓库与基线**：`asterinas/asterinas` @ `6b1ee83`
- **本轮已审范围**（全部读完，共 ~4,180 行）：
  - `kernel/core/src/vm/perms.rs`
  - `kernel/core/src/vm/vmar/{mod,handle,util,interval_set,rmap,vm_mapping}.rs`
  - `kernel/core/src/vm/vmar/vmar_impls/{mod,map,remap,unmap,protect,fork,access_alien,page_fault,query}.rs`
  - 联动核验调用方/被调方：`syscall/{mmap,mremap,mprotect,munmap,madvise}.rs`、`procfs/pid/task/mem.rs`、`ramfs/memfd.rs`、`ostd/src/mm/{vm_space,tlb}.rs`
- **待审下半部分**：`kernel/core/src/vm/page_cache/`（`cache_page.rs`、`mod.rs`、`vmo/mod.rs`、`vmo/options.rs`，约 2,645 行）

---

## 一、高危且用户态可直接触发的实现 Bug（Tier 1）

### 1. [P0 / 内核 Panic + 死循环 + 越权改写页表] 强制缺页路径违背 `read_alien` / `write_alien` 契约
- **涉及函数**：
  - `Vmar::read_alien` / `Vmar::write_alien` / `Vmar::query_page_with_required_flags`（[access_alien.rs](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/vm/vmar/vmar_impls/access_alien.rs#L30-L180)）
  - `VmMapping::handle_page_fault` / `handle_single_page_fault` / `handle_page_faults_around`（[vm_mapping.rs](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/vm/vmar/vm_mapping.rs#L373-L576), [vm_mapping.rs](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/vm/vmar/vm_mapping.rs#L632-L707)）
- **函数级需求/契约**：
  - `access_alien` 文档承诺：若目标页未映射或缺少所需 `PageFlags`，通过 `handle_page_fault`（带 `.force()` 强制缺页标记）使该页可访问。
  - `PageFaultInfo::is_forced`（[page_fault.rs](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/vm/vmar/vmar_impls/page_fault.rs#L43-L45)）与 `check_perms_for_page_fault`（[vm_mapping.rs](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/vm/vmar/vm_mapping.rs#L440-L448)）允许强制读访问无 `READ` 但有 `MAY_READ` 的映射（如 `PROT_NONE`），允许强制写访问私有 COW 只读映射（如 `PROT_READ` 且含 `MAY_WRITE`）。
- **实现违背点与触发路径**（可通过 `/proc/[pid]/mem` 或 `ptrace` 从用户态直接触发）：
  1. **内核 Panic（DoS）**：对拥有 `MAY_READ` 的 `PROT_NONE` 匿名映射调用 `read_alien`：
     - **已映射情形**（例如先 `PROT_READ | PROT_WRITE` 触发缺页，再 `mprotect(..., PROT_NONE)`）：`query_page_with_required_flags` 发现 PTE 缺少 `PageFlags::R`，发起强制读缺页 → `check_perms_for_page_fault` 放行 → `handle_single_page_fault` 命中 `Some(MappedRam)` 且行 478 权限判断为 `false` → **行 484 `assert!(is_write);` 直接触发内核 Panic**（因为这是一次读缺页，`is_write == false`）。
     - **未映射情形**：第 1 轮循环进入 `None` 分支，行 553 用 `self.perms`（不含 `READ`）映射了一个无 `R` 标志的 PTE；第 2 轮查询仍缺 `R`，再次触发强制读缺页进入 `Some(MappedRam)` → **同样在行 484 `assert!(is_write);` 内核 Panic**。
  2. **内核无限死循环（CPU 卡死 / DoS）**：对普通文件 `PROT_NONE` 映射（`syscall/mmap.rs:166` 会开启 `handle_page_faults_around`）调用 `read_alien`：
     - `handle_page_fault` 行 385 未排除 `is_forced()`，直接进入 `handle_page_faults_around`。第 1 轮用 `self.perms - WRITE`（仍无 `R`）完成映射并返回 `Ok(())`；此后 `query_page_with_required_flags` 的 `loop` 每次查询仍不含 `PageFlags::R`，再调 `handle_page_faults_around`，该函数发现页已存在直接跳过并返回 `Ok(())` → **永久死循环**。
  3. **越权持久化（破坏 `PROT_READ` 保护）**：对私有 `PROT_READ`（含 `MAY_WRITE`）映射调用 `write_alien`：
     - 进入 `handle_single_page_fault` 的 `Some(MappedRam)` 分支（若原未映射则第 1 轮先只读映射、第 2 轮进入该分支），行 506–520 直接在目标进程页表中写入 `PageFlags::W`。外星写入结束后，**目标进程自身的用户页表被永久改成可写**，违背了该映射的 `PROT_READ` 权限语义。

---

### 2. [P1 / 核心功能失效] `VmarMapOptions::build` 将已撤销可写能力的 `memfd` 只读映射误标为 `is_writable_tracked = true`
- **涉及函数**：
  - `VmarMapOptions::build`（[map.rs](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/vm/vmar/vmar_impls/map.rs#L337-L350)）
  - `MappedVmo::is_writable_tracked`（[vm_mapping.rs](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/vm/vmar/vm_mapping.rs#L937-L939)）
  - `MemfdInode::check_writable`（[memfd.rs](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/fs/fs_impls/ramfs/memfd.rs#L78-L91)）
- **函数级需求/契约**：
  - `MappedVmo::is_writable_tracked` 注释明确规定：仅当该 VMO 需要追踪可写映射 **且当前映射对 VMO 可写** 时才为 `true`。
  - `MemfdInode::check_writable` 在 memfd 带有 `F_SEAL_WRITE` 或 `F_SEAL_FUTURE_WRITE` 时，允许只读 `MAP_SHARED` 映射并通过 `may_perms.remove(VmPerms::MAY_WRITE)` 移除其可写能力。
- **实现违背点**：
  - `map.rs:342-343` 在调用 `memfd_inode.check_writable(perms, &mut may_perms)?;` 后**硬编码返回 `true`**，未检查 `may_perms.contains(VmPerms::MAY_WRITE)`。
- **反例与后果**（直接由用户态 `memfd_create` + `fcntl(F_ADD_SEALS)` + `mmap` 触发）：
  1. 对 `memfd` 添加 `F_SEAL_WRITE`（将 `WritableMappingStatus` 置为 `-1`），再用默认 `O_RDWR` fd 调用合法的 `mmap(NULL, 4096, PROT_READ, MAP_SHARED, fd, 0)`：`check_writable` 剥离了 `MAY_WRITE` 并返回 `Ok(())`，但 `is_writable_tracked` 仍为 `true` → `MappedVmo::new` 调用 `writable_mapping_status().map()` → **合法的只读共享映射被错误拒绝并返回 `EPERM`**。
  2. 对 `memfd` 添加 `F_SEAL_FUTURE_WRITE` 后，调用 `mmap(..., PROT_READ, MAP_SHARED, fd, 0)`：映射虽已被剥离 `MAY_WRITE`，却将 `WritableMappingStatus` 计数错误加 1 → 后续 `fcntl(fd, F_ADD_SEALS, F_SEAL_WRITE)` 调用 `deny()` 时**错误返回 `EBUSY`**。

---

### 3. [P1 / 失败路径破坏性修改状态] `VmarMapOptions::build` 与 `Vmar::remap` 在校验失败前已不可逆卸载旧映射
- **涉及函数**：
  - `VmarMapOptions::build`（[map.rs](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/vm/vmar/vmar_impls/map.rs#L248-L399)）
  - `Vmar::remap`（[remap.rs](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/vm/vmar/vmar_impls/remap.rs#L84-L181)）
- **函数级需求/契约**：
  - `VmarMapOptions::build` 承诺在构建时完成所有选项校验；失败调用不应破坏无关的现有映射。
  - `Vmar::remap` 明确注释遵循 Linux 语义（[remap.rs](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/vm/vmar/vmar_impls/remap.rs#L96-L98)）：被拒绝的调用不应修改已有映射。
- **实现违背点与反例**：
  1. **`VmarMapOptions::build`（`FixedReplace`）**：行 292 先执行 `alloc_free_region_exact_truncate` 永久卸载目标区间内已有映射，直到行 342（`memfd_inode.check_writable`）、行 349（`MappedVmo::new`）、行 353（私有设备映射返回 `EINVAL`）和行 390（`populate_device`）才检查并可能返回 `Err`。例如对设备文件调用 `mmap(existing_addr, 4096, PROT_READ, MAP_PRIVATE | MAP_FIXED, dev_fd, 0)` 会返回 `EINVAL`，但 `existing_addr` 原有映射已被彻底销毁。
  2. **`Vmar::remap`**：先在行 146 截断旧映射尾部（当 `new_size < old_size`），又在行 159 `alloc_free_region_exact_truncate` 销毁 `new_addr` 处的现有映射，**直到行 181 才执行 `check_lies_in_single_mapping(old_addr, old_size)?`**。例如 `old_addr..old_addr+2*PAGE_SIZE` 跨越两个相邻但权限不同的映射，`mremap(old_addr, 8192, 8192, MREMAP_MAYMOVE | MREMAP_FIXED, occupied_new_addr)` 返回 `EFAULT`，但 `occupied_new_addr` 处的原有映射已被永久销毁；若 `new_size < old_size` 且后续失败，旧映射尾部也已被永久销毁。

---

### 4. [P1 / 资源限制绕过] `Vmar::remap` 在 `RemapOldMappingAction::Keep`（`MREMAP_DONTUNMAP`）下绕过 `RLIMIT_AS`
- **涉及函数**：`Vmar::remap`（[remap.rs](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/vm/vmar/vmar_impls/remap.rs#L128-L139), [remap.rs](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/vm/vmar/vmar_impls/remap.rs#L205-L222)）
- **函数级需求/契约**：
  - `VmarInner::insert_try_merge`（[mod.rs](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/vm/vmar/vmar_impls/mod.rs#L281)）要求插入前必须保证不超出 `RLIMIT_AS`。
  - `RemapOldMappingAction::Keep` 保留旧映射并在新地址额外插入大小为 `new_size` 的新映射，`total_vm` 实际净增 `new_size`（扣除覆盖部分）。
- **实现违背点与反例**：
  - 行 128 仅在 `if new_size > old_size` 时检查 `check_extra_size_fits_rlimit(new_size - old_size)`。
  - 而 `sys_mremap` 对 `MREMAP_DONTUNMAP` 强制要求 `new_size == old_size`（[mremap.rs](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/syscall/mremap.rs#L59)），因此 `check_extra_size_fits_rlimit` **完全被跳过**。用户态进程反复调用 `mremap(addr, size, size, MREMAP_MAYMOVE | MREMAP_DONTUNMAP)` 可无限扩增虚拟地址空间，完全绕过 `RLIMIT_AS`。

---

## 二、内部函数契约违背与潜在 Panic（Tier 2）

### 5. [P2 / 潜在内核 Panic] `Vmar::resize_mapping` 在 `check_single_mapping = false` 扩容时对未映射空洞 `.unwrap()` Panic
- **位置**：[remap.rs](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/vm/vmar/vmar_impls/remap.rs#L35-L61)、[mod.rs](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/vm/vmar/vmar_impls/mod.rs#L534-L541)
- **不一致说明**：文档承诺 `check_single_mapping = false` 时若原范围未完全映射应返回 `Err`；实际仅检查起点 `find_one(&map_addr)`。当 `new_size > old_size` 且 `map_addr + old_size - 1` 位于空洞时（或 `old_size == 0`），`mod.rs:539` 的 `find_one(&(old_map_end - 1)).unwrap()` 直接 Panic。（目前唯一调用方 `sys_mremap` 仅在缩容时传 `false`，暂未从用户态触发。）

### 6. [P2 / 基础数据结构边界 Bug] `IntervalSet::find`（及 `take`）对空区间误报相交
- **位置**：[interval_set.rs](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/vm/vmar/interval_set.rs#L85-L95), [interval_set.rs](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/vm/vmar/interval_set.rs#L182-L202)
- **不一致说明**：函数承诺返回与 `range` 相交的所有区间，但 `IntervalIter::next`（以及 `IntervalDrain::next`）的 `peek_prev` 分支未检查 `range.start < range.end`。对 `[10, 20)` 内部或起点的空区间 `10..10` / `15..15`，`find()` 错误返回 `Some(10..20)`。
- **级联影响**：直接传空区间给 `Vmar::protect` / `Vmar::discard_pages` 会触发 `get_intersected_range` / `split_range` / `cursor_mut` Panic；且在 `Vmar::remap`（[remap.rs](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/vm/vmar/vmar_impls/remap.rs#L167)）遇到 `new_size == old_size` 时，`alloc_free_region_exact(old_range.end, 0)` 若紧邻下一映射也会被误判为冲突。

### 7. [P2 / 状态不一致] `Vmar::clear` 未清零 `total_vm` 与 `rss_counters`
- **位置**：[unmap.rs](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/vm/vmar/vmar_impls/unmap.rs#L14-L35)
- **不一致说明**：文档承诺调用后该 VMAR 成为空 VMAR；但实现未重置 `inner.total_vm = 0` 也未扣减 `rss_counters`。若外部仍持 `Arc<Vmar>` 查询 `get_mappings_total_size()` / `get_rss_counter()`（如 procfs `status`/`stat`），会读到清空前的陈旧非零计数。

### 8. [P2 / 边界与 Panic 契约缺陷] `VmMapping::split_range` 左贴边与未对齐边界处理错误
- **位置**：[vm_mapping.rs](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/vm/vmar/vm_mapping.rs#L752-L788)
- **不一致说明**：
  - 条件 2 使用 `mapping_range.contains(&range.end)`，当 `range.end == mapping_range.start`（不相交的左贴边区间）时仍误入该分支并触发 `split(mapping_range.start)` 的 `NonZeroUsize::new(0).unwrap()`；
  - `# Panics` 承诺起止未页对齐时 panic，但条件 4 完全不校验对齐，且 `split` 仅用 `debug_assert!`。

---

## 三、顺带发现的文档/契约失真（Tier 3）

1. **`VmarMapOffset::Map32Bit(Some(addr))`**（[map.rs](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/vm/vmar/vmar_impls/map.rs#L91-L98), [map.rs](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/vm/vmar/vmar_impls/map.rs#L312-L324)）：注释写明 `[addr, addr + size)` 超出 2 GiB 时返回错误，实际实现回退到 2 GiB 以下空闲区分配（符合 Linux 语义，属于注释失真）。
2. **`Vmar::remap` 的 `# Panics` 说明**（[remap.rs](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/vm/vmar/vmar_impls/remap.rs#L79-L83)）：注释声称 `new_addr == None && new_size <= old_size && action == Unmap` 会 panic，实际无断言且不会 panic。
3. **`VmarMapOptions::build` 校验声明**（[map.rs](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/vm/vmar/vmar_impls/map.rs#L188-L198), [map.rs](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/vm/vmar/vmar_impls/map.rs#L408-L444)）：声明在此校验所有选项且范围在 VMAR 内，但未检查 `size == 0`（会 `.unwrap()` panic）和 `is_userspace_vaddr_range`（依赖外层 `sys_mmap` 保证）。
4. **`Vmar::move_pt` 调用 `find_iomem_by_paddr` 时序违背前置契约**（[remap.rs](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/vm/vmar/vmar_impls/remap.rs#L263-L271) vs [vm_space.rs](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/ostd/src/mm/vm_space.rs#L444-L448)）：`find_iomem_by_paddr` 明确声明 `unmap` 后调用行为未定义，但 `move_pt` 先 `unmap` 再 `find_iomem_by_paddr(paddr).unwrap()`。

---

## 四、已排查并排除的假阳性（复核记录）
- `Vmar::clear` 未显式调用 `dispatch_tlb_flush()`：经核实 `CursorMut::unmap` 内部已调用 `dispatch_tlb_flush()`（[vm_space.rs](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/ostd/src/mm/vm_space.rs#L538)），非 Bug。
- `MapHandle::map_iomem` 未加 `rss_delta` 是否导致 `unmap` 下溢：经核实 `CursorMut::unmap` 对 `UntrackedIoMem` 不累加 `num_unmapped`（[vm_space.rs](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/ostd/src/mm/vm_space.rs#L507-L519)），非 Bug。
- `VmMapping::handle_single_page_fault` 中 `frame.reference_count() == 1` 是否永假：经核实 `VmQueriedItem::MappedRam` 持有借用 `FrameRef` 而非克隆后的 `UFrame`，逻辑成立，非 Bug。
- `VmMapping::handle_page_faults_around` 中 `vmo.valid_size()` 是否可能未页对齐：经核实 `Vmo::size()` 始终返回页对齐容量（[vmo/mod.rs](file:///data7/laix/allStudy/261207_Carina/Carina_C/asterinas/kernel/core/src/vm/page_cache/vmo/mod.rs#L456-L461)），非 Bug。
