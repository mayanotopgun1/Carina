#![verifier::loop_isolation(false)]
use vstd::prelude::*;

verus! {
macro_rules! input {
    (source = $s:expr, $($r:tt)*) => {
        let mut iter = $s.split_whitespace();
        input_inner!{iter, $($r)*}
    };
    ($($r:tt)*) => {
        #[allow(unused_mut)]
        let mut s = {
            use std::io::Read;
            let mut s = String::new();
            std::io::stdin().read_to_string(&mut s).unwrap();
            s
        };
        let mut iter = s.split_whitespace();
        input_inner!{iter, $($r)*}
    };
}

macro_rules! input_inner {
    ($iter:expr) => {};
    ($iter:expr, ) => {};

    ($iter:expr, $var:ident : $t:tt $($r:tt)*) => {
        let $var = read_value!($iter, $t);
        input_inner!{$iter $($r)*}
    };
}

macro_rules! read_value {
    ($iter:expr, ( $($t:tt),* )) => {
        ( $(read_value!($iter, $t)),* )
    };

    ($iter:expr, [ $t:tt ; $len:expr ]) => {
        (0..$len).map(|_| read_value!($iter, $t)).collect::<Vec<_>>()
    };

    ($iter:expr, chars) => {
        read_value!($iter, String).chars().collect::<Vec<char>>()
    };

    ($iter:expr, usize1) => {
        read_value!($iter, usize) - 1
    };

    ($iter:expr, $t:ty) => {
        $iter.next().unwrap().parse::<$t>().expect("Parse error")
    };
}

fn find(n: i32, v: i32) -> (result: Option<(i32, i32, i32)>) 
requires
_carina_spec_find::valid_input(n as int, v as int),
ensures
match result {
        None => !_carina_spec_find::solution_exists(n as int, v as int),
        Some((x, y, z)) => _carina_spec_find::is_valid_solution(
            x as int, y as int, z as int,
            n as int, v as int
        ),
    },
{
    for a in 0..=n {
        for b in 0..(n - a) 
/* carina-ps3-begin:find.loop2:invariant */
invariant
    0 <= a <= n,
    0 <= b < n - a,
/* carina-ps3-end */
{
            let c = n - a - b;
            
/* carina-ps3-begin:find.stmt4:proof */
assert(_carina_spec_find::is_valid_solution(a as int, b as int, (n - a - b) as int, n as int, v as int));
/* carina-ps3-end */
if a * 10000 + b * 5000 + c * 1000 == v {
                return Some((a, b, c));
            }
        }
    }
    None
}

           
            
               
               
     
                                                       
                                 
 


mod _carina_spec_find {
use super::*;
pub open spec fn is_valid_solution(x: int, y: int, z: int, n: int, v: int) -> bool {
    x >= 0 && y >= 0 && z >= 0 &&
    x + y + z == n &&
    10000 * x + 5000 * y + 1000 * z == v
}

pub open spec fn solution_exists(n: int, v: int) -> bool {
    exists|x: int, y: int, z: int| is_valid_solution(x, y, z, n, v)
}

pub open spec fn valid_input(n: int, v: int) -> bool {
    1 <= n && n <= 2000 &&
    1000 <= v && v <= 20000000 &&
    v % 1000 == 0
}
}
}

fn main() {
    input! {
        n: i32,
        v: i32,
    }
    let (x, y, z) = find(n, v).unwrap_or((-1, -1, -1));
    println!("{} {} {}", x, y, z)
}
