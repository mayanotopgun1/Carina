use vstd::prelude::*;

verus! {


fn solve(s: i64, c: i64) -> (result: i64) 
requires
    (s as int) >= 1 &&
    (s as int) <= 1000000000000 &&
    (c as int) >= 1 &&
    (c as int) <= 1000000000000,
ensures
    (result as int) == _carina_spec_solve::max_scc_groups((s as int), (c as int)),
    (result as int) >= 0
{
    if c <= 1 {
        return 0;
    }

    if s * 2 >= c {
        return c/2;
    }


    // s*2 < c の場合
    // s個は絶対作る。残りのパーツでできるだけsccを作る
    let ans = s + (c - s * 2) / 4;
    return ans;
}

mod _carina_spec_solve {
use super::*;
pub open spec fn c_pairs(c_count: int) -> int {
    c_count / 2
}

pub open spec fn feasible_conversion(s_count: int, c_count: int, groups: int, conversions: int) -> bool {
    0 <= conversions &&
    conversions <= c_count / 2 &&
    groups <= s_count + conversions &&
    2 * groups <= c_count - 2 * conversions
}

pub open spec fn feasible_group_count(s_count: int, c_count: int, groups: int) -> bool {
    exists|conversions: int|
        #[trigger] feasible_conversion(s_count, c_count, groups, conversions)
}

pub open spec fn max_scc_groups(s_count: int, c_count: int) -> int {
    if c_count <= 1 {
        0
    } else if s_count * 2 >= c_count {
        c_count / 2
    } else {
        s_count + (c_count - s_count * 2) / 4
    }
}
}
}
