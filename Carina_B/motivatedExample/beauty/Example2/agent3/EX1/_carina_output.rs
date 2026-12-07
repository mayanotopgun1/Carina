// Decimal UTF-8 byte model for Rust's default Display formatting of integers.
// The lifting layer supplies evaluated integer values and literal UTF-8 bytes.
// These definitions are checked by Verus; they do not trust an I/O operation.
use vstd::prelude::*;

verus! {
pub trait Integer {
    spec fn to_int(self) -> int;
}

impl Integer for i8 {
    open spec fn to_int(self) -> int { self as int }
}
impl Integer for i16 {
    open spec fn to_int(self) -> int { self as int }
}
impl Integer for i32 {
    open spec fn to_int(self) -> int { self as int }
}
impl Integer for i64 {
    open spec fn to_int(self) -> int { self as int }
}
impl Integer for i128 {
    open spec fn to_int(self) -> int { self as int }
}
impl Integer for isize {
    open spec fn to_int(self) -> int { self as int }
}
impl Integer for u8 {
    open spec fn to_int(self) -> int { self as int }
}
impl Integer for u16 {
    open spec fn to_int(self) -> int { self as int }
}
impl Integer for u32 {
    open spec fn to_int(self) -> int { self as int }
}
impl Integer for u64 {
    open spec fn to_int(self) -> int { self as int }
}
impl Integer for u128 {
    open spec fn to_int(self) -> int { self as int }
}
impl Integer for usize {
    open spec fn to_int(self) -> int { self as int }
}

pub open spec fn unsigned_decimal(value: nat) -> Seq<u8>
    decreases value
{
    if value < 10 {
        seq![(48 + value) as u8]
    } else {
        unsigned_decimal(value / 10) + seq![(48 + value % 10) as u8]
    }
}

pub open spec fn decimal(value: int) -> Seq<u8> {
    if value < 0 {
        seq![45u8] + unsigned_decimal((-value) as nat)
    } else {
        unsigned_decimal(value as nat)
    }
}

pub trait DisplayValue {
    spec fn to_bytes(self) -> Seq<u8>;
}

impl DisplayValue for i8 {
    open spec fn to_bytes(self) -> Seq<u8> { decimal(self as int) }
}
impl DisplayValue for i16 {
    open spec fn to_bytes(self) -> Seq<u8> { decimal(self as int) }
}
impl DisplayValue for i32 {
    open spec fn to_bytes(self) -> Seq<u8> { decimal(self as int) }
}
impl DisplayValue for i64 {
    open spec fn to_bytes(self) -> Seq<u8> { decimal(self as int) }
}
impl DisplayValue for i128 {
    open spec fn to_bytes(self) -> Seq<u8> { decimal(self as int) }
}
impl DisplayValue for isize {
    open spec fn to_bytes(self) -> Seq<u8> { decimal(self as int) }
}
impl DisplayValue for u8 {
    open spec fn to_bytes(self) -> Seq<u8> { decimal(self as int) }
}
impl DisplayValue for u16 {
    open spec fn to_bytes(self) -> Seq<u8> { decimal(self as int) }
}
impl DisplayValue for u32 {
    open spec fn to_bytes(self) -> Seq<u8> { decimal(self as int) }
}
impl DisplayValue for u64 {
    open spec fn to_bytes(self) -> Seq<u8> { decimal(self as int) }
}
impl DisplayValue for u128 {
    open spec fn to_bytes(self) -> Seq<u8> { decimal(self as int) }
}
impl DisplayValue for usize {
    open spec fn to_bytes(self) -> Seq<u8> { decimal(self as int) }
}
impl DisplayValue for &str {
    open spec fn to_bytes(self) -> Seq<u8> {
        self@.map(|_i: int, c: char| c as u8)
    }
}

pub open spec fn render<T: DisplayValue>(value: T) -> Seq<u8> {
    value.to_bytes()
}
}
