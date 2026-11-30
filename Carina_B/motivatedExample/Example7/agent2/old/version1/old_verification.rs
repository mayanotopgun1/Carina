use vstd::prelude::*;

verus! {


fn solve(l: i64) -> (result: i64) 
ensures
result == _carina_spec_solve::max_volume(l),
_carina_spec_solve::abs_real(result - _carina_spec_solve::max_volume(l)) <= 1.0 / 1000000.0,
{
/* carina-ps3-begin:solve.entry:proof */
assert(_carina_spec_solve::valid_sides((l as real) / 3.0, (l as real) / 3.0, (l as real) / 3.0, l));
/* carina-ps3-end */

    
/* carina-ps3-begin:solve.stmt1:proof */
assert(_carina_spec_solve::volume((l as real) / 3.0, (l as real) / 3.0, (l as real) / 3.0) == _carina_spec_solve::max_volume(l));
/* carina-ps3-end */
let a = l/3;
    (a*a*a * 1000000) / 1000000
}

mod _carina_spec_solve {
use super::*;
pub open spec fn abs_real(x: real) -> real {
    if x >= 0.0 { x } else { -x }
}

pub open spec fn volume(a: real, b: real, c: real) -> real {
    a * b * c
}

pub open spec fn valid_sides(a: real, b: real, c: real, l: int) -> bool {
    a > 0.0 && b > 0.0 && c > 0.0 && a + b + c == l as real
}

pub open spec fn max_volume(l: int) -> real {
    (l as real / 3.0) * (l as real / 3.0) * (l as real / 3.0)
}
}
}
