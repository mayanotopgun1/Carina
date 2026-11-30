use vstd::prelude::*;

verus! {


fn solve(a: u64, b: u64, c: u64, k: u64) -> (result: u64) 
requires
    _carina_spec_solve::valid_input(a as int, b as int, c as int, k as int),
ensures
    result as int == _carina_spec_solve::max_sum(a as int, b as int, c as int, k as int),
{
    let mut r = k;
    let x = 
        if r >= a {
            a
        } else {
            r
        };
        r -= x;

        let y =
        if r >= b {
            b
        } else {
            r
        };
        r -= y;
    
        let z =
        if r >= c {
            c
        } else {
            r
        };
        //r -= z;
    
        x - z
}

mod _carina_spec_solve {
use super::*;
pub open spec fn valid_input(a: int, b: int, c: int, k: int) -> bool {
    0 <= a && 0 <= b && 0 <= c &&
    1 <= k && k <= a + b + c &&
    a + b + c <= 2000000000
}

pub open spec fn max_sum(a: int, b: int, c: int, k: int) -> int {
    let ones = if k < a { k } else { a };
    let negatives = if k > a + b { k - a - b } else { 0 };
    ones - negatives
}

pub open spec fn is_decimal_with_newline(n: int, out: Seq<u8>) -> bool;

pub open spec fn output_spec(a: int, b: int, c: int, k: int, out: Seq<u8>) -> bool {
    is_decimal_with_newline(max_sum(a, b, c, k), out)
}
}
}
