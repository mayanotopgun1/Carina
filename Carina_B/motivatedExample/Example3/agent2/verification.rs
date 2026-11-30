use vstd::prelude::*;

verus! {


fn solve(n: u8, k: u8) -> (result: u8) 
requires
    _carina_spec_solve::valid_input(n as int, k as int),
ensures
    result as int == _carina_spec_solve::min_difference(n as int, k as int),
{
/* carina-ps3-begin:solve.entry:proof */
assert((n % k) as int == _carina_spec_solve::min_difference(n as int, k as int));
/* carina-ps3-end */

    n % k
}

mod _carina_spec_solve {
use super::*;
pub open spec fn valid_input(n: int, k: int) -> bool {
    1 <= n && n <= 100 && 1 <= k && k <= 100
}

pub open spec fn min_difference(n: int, k: int) -> int {
    if k <= 0 {
        0
    } else {
        n % k
    }
}
}
}
