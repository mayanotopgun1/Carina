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
pub enum FizzBuzzItem {
    Number(int),
    Fizz,
    Buzz,
    FizzBuzz,
}

pub open spec fn valid_n(n: int) -> bool {
    1 <= n && n <= 1000000
}

pub open spec fn fizzbuzz_item(i: int) -> FizzBuzzItem
    recommends i >= 1
{
    if i % 15 == 0 {
        FizzBuzzItem::FizzBuzz
    } else if i % 3 == 0 {
        FizzBuzzItem::Fizz
    } else if i % 5 == 0 {
        FizzBuzzItem::Buzz
    } else {
        FizzBuzzItem::Number(i)
    }
}

pub open spec fn numeric_value(i: int) -> int
    recommends i >= 1
{
    match fizzbuzz_item(i) {
        FizzBuzzItem::Number(v) => v,
        _ => 0,
    }
}

pub open spec fn fizzbuzz_sum(n: int) -> int
    decreases n
{
    if n <= 0 {
        0
    } else {
        fizzbuzz_sum(n - 1) + numeric_value(n)
    }
}

pub open spec fn correct_result(n: int, result: int) -> bool {
    valid_n(n) && result == fizzbuzz_sum(n)
}
}
}
