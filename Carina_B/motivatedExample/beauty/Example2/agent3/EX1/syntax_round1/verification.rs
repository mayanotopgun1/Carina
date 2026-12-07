#![verifier::loop_isolation(false)]
#[path = "_carina_output.rs"]
mod _carina_output;
use vstd::prelude::*;

verus! {
use std::io;
use std::str::FromStr;

fn call(n: i32)  -> (result: Ghost<Seq<u8>>) 
requires
    3 <= n && (n as int) <= 10000,
ensures
    result@ == _carina_spec_call::expected_output(n as int),
{
let ghost mut _carina_output_trace: Seq<u8> = Seq::empty();
let _carina_output_unit: () = {

    for i in 1..n+1
        invariant
            3 <= n,
            (n as int) <= 10000,
            (i as int) >= 1,
            (i as int) <= (n as int) + 1,
            _carina_output_trace + _carina_spec_call::build_output(n as int, i as int) == _carina_spec_call::build_output(n as int, 1),
    {
        let mut x = i;
        if x % 3 == 0 {
            let _carina_output_stmt_0: () = {
let _carina_output_arg_0_0 = (i);
proof {
    _carina_spec_call::render_eq_int_to_bytes(i as int);
    assert(_carina_output::render(_carina_output_arg_0_0) == _carina_spec_call::int_to_bytes(i as int));
    _carina_output_trace = _carina_output_trace + seq![32u8] + _carina_output::render(_carina_output_arg_0_0);
}
};;
        }
        else if x % 10 == 3 {
            let _carina_output_stmt_1: () = {
let _carina_output_arg_1_0 = (i);
proof {
    _carina_spec_call::render_eq_int_to_bytes(i as int);
    assert(_carina_output::render(_carina_output_arg_1_0) == _carina_spec_call::int_to_bytes(i as int));
    _carina_output_trace = _carina_output_trace + seq![32u8] + _carina_output::render(_carina_output_arg_1_0);
}
};;
        }
    }
    let _carina_output_stmt_2: () = {

proof {
    _carina_output_trace = _carina_output_trace + seq![10u8];
}
};;

};
Ghost(_carina_output_trace)
}

           

                            
                                
                                   
                                                                             

                                      

            
 



mod _carina_spec_call {
use super::*;
pub open spec fn int_to_bytes(n: int) -> Seq<u8>
    recommends n >= 1
    decreases n
{
    if n < 10 {
        seq![(n + 48) as u8]
    } else {
        int_to_bytes(n / 10).add(seq![(n % 10 + 48) as u8])
    }
}

pub open spec fn satisfies_condition(i: int) -> bool
    recommends i >= 1
{
    i % 3 == 0 || i % 10 == 3
}

pub open spec fn build_output(n: int, i: int) -> Seq<u8>
    recommends 1 <= i <= n + 1
    decreases n + 1 - i
{
    if i > n {
        seq![10u8]
    } else if satisfies_condition(i) {
        seq![32u8].add(int_to_bytes(i)).add(build_output(n, i + 1))
    } else {
        build_output(n, i + 1)
    }
}

pub open spec fn expected_output(n: int) -> Seq<u8>
    recommends n >= 3
{
    build_output(n, 1)
}

pub proof fn render_eq_int_to_bytes(i: int)
    requires i >= 1
    ensures _carina_output::unsigned_decimal(i as nat) == int_to_bytes(i)
    decreases i
{
    if i < 10 {
    } else {
        render_eq_int_to_bytes(i / 10);
    }
}
}
}

fn main() {

    let stdin = io::stdin();
    let mut buf = String::new();
    stdin.read_line(&mut buf).ok();
    let mut it = buf.split_whitespace().map(|n| usize::from_str(n).unwrap());

    let n = it.next().unwrap() as i32;

    call(n);
}
