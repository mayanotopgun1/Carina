use vstd::prelude::*;

verus! {

#[verifier::nonlinear]


fn solve(n: u64) -> (result: u64) 
requires
    _carina_spec_solve::valid_n(n as int),
ensures
    _carina_spec_solve::correct_result(n as int, result as int),
{
    let all_sum = n * (n - 1) / 2;
    let sum_3 = ((n/3) * ((n/3)-1) / 2) * 3;
    let sum_5 = ((n/5) * ((n/5)-1) / 2) * 5;
    let sum_15 = ((n/15) * ((n/15)-1) / 2) * 15;

    all_sum - (sum_3 + sum_5 - sum_15)
}

mod _carina_spec_solve {
use super::*;
pub open spec fn valid_n(n: int) -> bool {
    n == 15
}

pub open spec fn correct_result(n: int, result: int) -> bool {
    valid_n(n) && result == n * (n - 1) / 2
        - (((n / 3) * ((n / 3) - 1) / 2) * 3
            + ((n / 5) * ((n / 5) - 1) / 2) * 5
            - ((n / 15) * ((n / 15) - 1) / 2) * 15)
}
}
}
