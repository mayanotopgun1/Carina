use vstd::prelude::*;

verus! {


fn solve(l: i64) -> (result: i64) 
requires 1 <= (l as int) && (l as int) <= 1000,
ensures _carina_spec_solve::volume_ok((result as real), (l as int)),
ensures (result as real) >= 0.0,
{
    let a = l/3;
    (a*a*a * 1000000) / 1000000
}

mod _carina_spec_solve {
use super::*;
pub open spec fn expected_max_volume(l: int) -> real {
    (l as real) * (l as real) * (l as real) / 27.0
}

pub open spec fn abs_real(x: real) -> real {
    if x >= 0.0 { x } else { -x }
}

pub open spec fn valid_box_sides(a: real, b: real, c: real, l: int) -> bool {
    a > 0.0 && b > 0.0 && c > 0.0 && a + b + c == l as real
}

pub open spec fn box_volume(a: real, b: real, c: real) -> real {
    a * b * c
}

pub open spec fn maximum_volume_property(v: real, l: int) -> bool {
    forall|a: real, b: real, c: real|
        valid_box_sides(a, b, c, l) ==> box_volume(a, b, c) <= v
}

pub open spec fn tolerance() -> real {
    1.0 / 1000000.0
}

pub open spec fn volume_ok(result: real, l: int) -> bool {
    abs_real(result - expected_max_volume(l)) <= tolerance()
    ||
    (expected_max_volume(l) > 0.0 &&
     abs_real(result - expected_max_volume(l)) / expected_max_volume(l) <= tolerance())
}
}
}
