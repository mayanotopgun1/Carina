use vstd::prelude::*;

verus! {

#[verifier::nonlinear]


fn solve(n: u64) -> (result: u64) 
requires
    _carina_spec_solve::valid_input(n as int),
ensures
    _carina_spec_solve::correct_output(n as int, result as int),
{
    let all_sum = n * (n - 1) / 2;
    let sum_3 = ((n/3) * ((n/3)-1) / 2) * 3;
    let sum_5 = ((n/5) * ((n/5)-1) / 2) * 5;
    let sum_15 = ((n/15) * ((n/15)-1) / 2) * 15;

    all_sum - (sum_3 + sum_5 - sum_15)
}

mod _carina_spec_solve {
use super::*;
pub open spec fn valid_input(n: int) -> bool {
    1 <= n && n <= 1000000
}

pub open spec fn is_fizzbuzz(i: int) -> bool {
    i % 3 == 0 && i % 5 == 0
}

pub open spec fn is_fizz(i: int) -> bool {
    !(i % 3 == 0 && i % 5 == 0) && i % 3 == 0
}

pub open spec fn is_buzz(i: int) -> bool {
    !(i % 3 == 0 && i % 5 == 0) && !(i % 3 == 0) && i % 5 == 0
}

pub open spec fn is_numeric_term(i: int) -> bool {
    !(i % 3 == 0 && i % 5 == 0) && !(i % 3 == 0) && !(i % 5 == 0)
}

pub open spec fn term_contribution(i: int) -> int {
    if is_numeric_term(i) { i } else { 0 }
}

pub open spec fn sum_numeric_terms(n: int) -> int
    decreases n
{
    if n <= 0 {
        0
    } else {
        term_contribution(n) + sum_numeric_terms(n - 1)
    }
}

pub open spec fn correct_output(n: int, out: int) -> bool {
    valid_input(n) && out == sum_numeric_terms(n)
}

}
}
