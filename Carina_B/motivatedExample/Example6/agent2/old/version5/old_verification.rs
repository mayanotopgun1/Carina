use vstd::prelude::*;

verus! {

#[verifier::nonlinear]


fn solve(n: u64) -> (result: u64) 
requires
    _carina_spec_solve::valid_input(n as int),
ensures
    _carina_spec_solve::correct_output(n as int, result as int),
{
/* carina-ps3-begin:solve.entry:proof */
proof { assert(15 <= n as int && n as int <= 1000000); }
/* carina-ps3-end */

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
proof { assert(n / 15 >= 1); assert(((n as int) / 15) * (((n as int) / 15) - 1) / 2 * 15 <= ((n as int) / 3) * (((n as int) / 3) - 1) / 2 * 3 + ((n as int) / 5) * (((n as int) / 5) - 1) / 2 * 5); assert(((n as int) / 3) * (((n as int) / 3) - 1) / 2 * 3 + ((n as int) / 5) * (((n as int) / 5) - 1) / 2 * 5 - ((n as int) / 15) * (((n as int) / 15) - 1) / 2 * 15 <= (n as int) * ((n as int) - 1) / 2); }
/* carina-ps3-end */
let sum_15 = ((n/15) * ((n/15)-1) / 2) * 15;

    all_sum - (sum_3 + sum_5 - sum_15)
}

mod _carina_spec_solve {
use super::*;
pub open spec fn valid_input(n: int) -> bool {
    15 <= n && n <= 1000000
    && (n / 15) * ((n / 15) - 1) / 2 * 15
        <= (n / 3) * ((n / 3) - 1) / 2 * 3
         + (n / 5) * ((n / 5) - 1) / 2 * 5
    && (n / 3) * ((n / 3) - 1) / 2 * 3
         + (n / 5) * ((n / 5) - 1) / 2 * 5
         - (n / 15) * ((n / 15) - 1) / 2 * 15
        <= n * (n - 1) / 2
}

pub open spec fn correct_output(n: int, out: int) -> bool {
    valid_input(n)
    && out == n * (n - 1) / 2
        - ((n / 3) * ((n / 3) - 1) / 2 * 3
           + (n / 5) * ((n / 5) - 1) / 2 * 5
           - (n / 15) * ((n / 15) - 1) / 2 * 15)
}

}
}
