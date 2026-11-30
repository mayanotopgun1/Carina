use vstd::prelude::*;

verus! {


fn solve(mut a: u64, mut b: u64, k: u64) -> (result: (u64, u64)) 
requires
    _carina_spec_solve::valid_input(a as int, b as int, k as int),
ensures
    _carina_spec_solve::correct_output(a as int, b as int, k as int, result.0 as int, result.1 as int),
{
    if a >= k {
        a -= k;
    } else {
        b -= k - a;
        a = 0;
    }

    (a, b)
}

mod _carina_spec_solve {
use super::*;
pub open spec fn valid_input(a: int, b: int, k: int) -> bool {
    0 <= a && a <= 1000000000000 &&
    0 <= b && b <= 1000000000000 &&
    0 <= k && k <= 1000000000000 &&
    k <= a + b
}

pub open spec fn final_takahashi(a: int, k: int) -> int {
    if k <= a { a - k } else { 0 }
}

pub open spec fn final_aoki(a: int, b: int, k: int) -> int {
    if k <= a {
        b
    } else if k - a <= b {
        b - (k - a)
    } else {
        0
    }
}

pub open spec fn correct_output(a: int, b: int, k: int, t: int, ao: int) -> bool {
    valid_input(a, b, k) &&
    t == final_takahashi(a, k) &&
    ao == final_aoki(a, b, k)
}
}
}
