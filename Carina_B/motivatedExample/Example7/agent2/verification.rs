use vstd::prelude::*;

verus! {


fn solve(l: i64) -> (result: i64) 
requires 1 <= (l as int) && (l as int) <= 1000,
ensures _carina_spec_solve::error_ok((result as real), _carina_spec_solve::max_volume((l as int))),
{
    let a = l/3;
    
/* carina-ps3-begin:solve.stmt2:proof */
proof {
    assert((a as int) == (l as int) / 3);
    assert(0 <= (a as int) && (a as int) <= 333) by (nonlinear_arith)
        requires (l as int) >= 1, (l as int) <= 1000, (a as int) == (l as int) / 3;
    assert((a as int) * (a as int) <= 0x7fff_ffff_ffff_ffff) by (nonlinear_arith)
        requires 0 <= (a as int), (a as int) <= 333;
    assert((a as int) * (a as int) * (a as int) <= 0x7fff_ffff_ffff_ffff) by (nonlinear_arith)
        requires 0 <= (a as int), (a as int) <= 333;
    assert((a as int) * (a as int) * (a as int) * 1000000 <= 0x7fff_ffff_ffff_ffff) by (nonlinear_arith)
        requires 0 <= (a as int), (a as int) <= 333;
    assert((a as int) * (a as int) * (a as int) * 1000000 / 1000000 == (a as int) * (a as int) * (a as int));
}
/* carina-ps3-end */
(a*a*a * 1000000) / 1000000
}

mod _carina_spec_solve {
use super::*;
pub open spec fn abs_real(x: real) -> real {
    if x >= 0.0 { x } else { -x }
}

pub open spec fn max_volume(l: int) -> real {
    let x = l / 3;
    (x * x * x) as real
}

pub open spec fn error_ok(actual: real, expected: real) -> bool {
    abs_real(actual - expected) <= 1real / 1000000real
    || abs_real(actual - expected) <= (1real / 1000000real) * abs_real(expected)
}
}
}
