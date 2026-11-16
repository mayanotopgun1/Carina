use vstd::prelude::*;

verus! {

#[verifier::nonlinear]


fn solve(n: u64) -> (result: u64) 
requires
    n >= 1 && n <= 1000000,
ensures
    result as int == _carina_spec_solve::numeric_sum(n as int),
{
    let all_sum = n * (n + 1) / 2;
    let sum_3 = ((n/3) * ((n/3)+1) / 2) * 3;
    let sum_5 = ((n/5) * ((n/5)+1) / 2) * 5;
    let sum_15 = ((n/15) * ((n/15)+1) / 2) * 15;

    all_sum - (sum_3 + sum_5 - sum_15)
}

mod _carina_spec_solve {
use super::*;
pub open spec fn all_sum(n: int) -> int {
    n * (n + 1) / 2
}

pub open spec fn sum_multiples(n: int, k: int) -> int
    requires k > 0
{
    k * ((n / k) * ((n / k) + 1) / 2)
}

pub open spec fn numeric_sum(n: int) -> int {
    all_sum(n) - sum_multiples(n, 3) - sum_multiples(n, 5) + sum_multiples(n, 15)
}
}
}
