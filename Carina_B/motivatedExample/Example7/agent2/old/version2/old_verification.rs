use vstd::prelude::*;

verus! {


fn solve(l: i64) -> (result: i64) 
requires 1 <= (l as int) <= 1000,
ensures _carina_spec_solve::approx_equal((result as real), _carina_spec_solve::max_volume((l as int))),
{
    let a = l/3;
    (a*a*a * 1000000) / 1000000
}

mod _carina_spec_solve {
use super::*;
pub open spec fn volume(a: real, b: real, c: real) -> real {
    a * b * c
}

pub open spec fn feasible_sides(l: int, a: real, b: real, c: real) -> bool {
    a > 0.0 && b > 0.0 && c > 0.0 && a + b + c == (l as real)
}

pub open spec fn optimal_side(l: int) -> real {
    (l as real) / 3.0
}

pub open spec fn max_volume(l: int) -> real {
    volume(optimal_side(l), optimal_side(l), optimal_side(l))
}

pub open spec fn abs_real(x: real) -> real {
    if x >= 0.0 { x } else { -x }
}

pub open spec fn approx_equal(a: real, b: real) -> bool {
    abs_real(a - b) <= 0.000001 || abs_real(a - b) <= 0.000001 * abs_real(b)
}
}
}
