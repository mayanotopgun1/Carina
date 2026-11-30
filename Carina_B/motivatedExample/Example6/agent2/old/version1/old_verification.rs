use vstd::prelude::*;

verus! {


fn solve(n: u64) -> (result: u64) 
requires
    _carina_spec_solve::is_valid_n(n as int),
ensures
    result as int == _carina_spec_solve::fizzbuzz_sum(n as int),
{
    let all_sum = n * (n - 1) / 2;
    let sum_3 = ((n/3) * ((n/3)-1) / 2) * 3;
    let sum_5 = ((n/5) * ((n/5)-1) / 2) * 5;
    let sum_15 = ((n/15) * ((n/15)-1) / 2) * 15;

    all_sum - (sum_3 + sum_5 - sum_15)
}

mod _carina_spec_solve {
use super::*;
pub open spec fn is_valid_n(n: int) -> bool {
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
    !(i % 3 == 0) && !(i % 5 == 0)
}

pub open spec fn numeric_contribution(i: int) -> int {
    if is_numeric_term(i) { i } else { 0 }
}

pub open spec fn fizzbuzz_sum(n: int) -> int
    decreases n
{
    if n <= 0 {
        0
    } else {
        fizzbuzz_sum(n - 1) + numeric_contribution(n)
    }
}

pub open spec fn decimal_bytes(x: int) -> Seq<u8>
    decreases x
{
    if x < 10 {
        seq![(48 + x) as u8]
    } else {
        decimal_bytes(x / 10) + seq![(48 + x % 10) as u8]
    }
}

pub open spec fn output_bytes_for_n(n: int) -> Seq<u8> {
    decimal_bytes(fizzbuzz_sum(n)) + seq![10u8]
}

pub open spec fn output_is_correct(n: int, out: Seq<u8>) -> bool {
    is_valid_n(n) && out == output_bytes_for_n(n)
}

}
}
