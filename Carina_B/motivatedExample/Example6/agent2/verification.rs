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
    
/* carina-ps3-begin:solve.stmt2:proof */
proof { assert(n / 3 >= 1); }
/* carina-ps3-end */
let sum_3 = ((n/3) * ((n/3)-1) / 2) * 3;
    
/* carina-ps3-begin:solve.stmt3:proof */
proof { assert(n / 5 >= 1); }
/* carina-ps3-end */
let sum_5 = ((n/5) * ((n/5)-1) / 2) * 5;
    
/* carina-ps3-begin:solve.stmt4:proof */
proof { assert(n / 15 >= 1); }
/* carina-ps3-end */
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

pub open spec fn solve_formula(n: int) -> int {
    n * (n - 1) / 2
    - ( ((n/3) * ((n/3)-1) / 2) * 3
      + ((n/5) * ((n/5)-1) / 2) * 5
      - ((n/15) * ((n/15)-1) / 2) * 15 )
}

pub open spec fn valid_n(n: int) -> bool {
    15 <= n && n <= 1000000
    && solve_formula(n) >= 0
    && ((n/3) * ((n/3)-1) / 2) * 3 + ((n/5) * ((n/5)-1) / 2) * 5 >= ((n/15) * ((n/15)-1) / 2) * 15
}

pub open spec fn correct_result(n: int, result: int) -> bool {
    valid_n(n) && result == solve_formula(n)
}
}
}
