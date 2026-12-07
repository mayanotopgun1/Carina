#![verifier::loop_isolation(false)]
#[path = "_carina_output.rs"]
mod _carina_output;
use vstd::prelude::*;

verus! {
fn _carina_core(a: u32, b: u32)  -> (result: Ghost<Seq<u8>>) 
requires
    1 <= a && a <= 100,
    1 <= b && b <= 100,
ensures
    result@ == _carina_spec__carina_core::expected_output(a as int, b as int),
{
let ghost mut _carina_output_trace: Seq<u8> = Seq::empty();
let _carina_output_unit: () = {
    proof {
        assert(a * b <= 10000u32) by (nonlinear_arith)
            requires 1 <= a && a <= 100u32, 1 <= b && b <= 100u32;
        assert((a + b) * 2 <= 400u32) by (nonlinear_arith)
            requires 1 <= a && a <= 100u32, 1 <= b && b <= 100u32;
    }
    let area = a * b;
    let perimeter = (a + b) * 2;
    let _carina_output_stmt_0: () = {
let _carina_output_arg_0_0 = (area);
let _carina_output_arg_0_1 = (perimeter);
proof {
    _carina_output_trace = _carina_output_trace + _carina_output::render(_carina_output_arg_0_0) + seq![32u8] + _carina_output::render(_carina_output_arg_0_1) + seq![10u8];
    _carina_spec__carina_core::lemma_unsigned_decimal_eq_int_to_digits(area as int);
    _carina_spec__carina_core::lemma_unsigned_decimal_eq_int_to_digits(perimeter as int);
    assert(_carina_output::render(_carina_output_arg_0_0) == _carina_spec__carina_core::int_to_digits(area as int));
    assert(_carina_output::render(_carina_output_arg_0_1) == _carina_spec__carina_core::int_to_digits(perimeter as int));
    assert(_carina_output_trace == _carina_spec__carina_core::expected_output(a as int, b as int));
}
};;

};
Ghost(_carina_output_trace)
}

           
                               
                                                 
                                         

                                                       
                                                       
                       
 


mod _carina_spec__carina_core {
use super::*;
pub open spec fn rectangle_area(a: int, b: int) -> int {
    a * b
}

pub open spec fn rectangle_perimeter(a: int, b: int) -> int {
    2 * (a + b)
}

pub open spec fn int_to_digits(n: int) -> Seq<u8>
    recommends n >= 0
    decreases n
{
    if n < 10 {
        seq![(('0' as int + n) as u8)]
    } else {
        int_to_digits(n / 10).add(seq![(('0' as int + (n % 10)) as u8)])
    }
}

pub open spec fn expected_output(a: int, b: int) -> Seq<u8> {
    let area = rectangle_area(a, b);
    let perim = rectangle_perimeter(a, b);
    int_to_digits(area).add(seq![32u8]).add(int_to_digits(perim)).add(seq![10u8])
}

pub proof fn lemma_unsigned_decimal_eq_int_to_digits(n: int)
    requires n >= 0
    ensures _carina_output::unsigned_decimal(n as nat) == int_to_digits(n)
    decreases n
{
    if n < 10 {
    } else {
        lemma_unsigned_decimal_eq_int_to_digits(n / 10);
    }
}
}
}

fn main() {
    let mut ab = String::new();
    std::io::stdin().read_line(&mut ab).unwrap();
    let mut iter = ab.split_whitespace();

    let a: u32 = iter.next().unwrap().parse().unwrap();
    let b: u32 = iter.next().unwrap().parse().unwrap();
    _carina_core(a, b);
}
