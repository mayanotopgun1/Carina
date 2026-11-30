use vstd::prelude::*;

verus! {


fn solve(l: i64) -> (result: i64) 
requires 1 <= (l as int) && (l as int) <= 1000,
ensures _carina_spec_solve::error_ok((result as real), _carina_spec_solve::max_volume((l as int))),
{
    let a = l/3;
    (a*a*a * 1000000) / 1000000
}

mod _carina_spec_solve {
use super::*;
pub open spec fn abs_real(x: real) -> real {
    if x >= 0.0 { x } else { -x }
}

pub open spec fn max_volume(l: int) -> real {
    let x = (l as real) / 3.0;
    x * x * x
}

pub open spec fn error_ok(actual: real, expected: real) -> bool {
    abs_real(actual - expected) <= 1.0 / 1000000.0
    || abs_real(actual - expected) <= (1.0 / 1000000.0) * abs_real(expected)
}
}
}
