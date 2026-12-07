Creates a device ID from the encoded `u64` value.

Returns `None` if the major or minor device number is not falling in the valid range.

A major ID is a 12-bit integer, thus falling in the range of `0..(1u16 << 12)`.

A minor ID is a 20-bit integer, thus falling in the range of `0..(1u32 << 20)`.
