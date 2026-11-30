
use vstd::prelude::*;

verus! {

fn solve(n: i32) -> (result: i32)
    requires
        _carina_spec_solve::valid_input(n as int),
    ensures
        result as int
            == _carina_spec_solve::fizzbuzz_numeric_sum(n as nat) as int,
{
    let mut w = 0;

    for c in 1..=n
        invariant
            1 <= c as int,
            c as int <= n as int + 1,
            n as int <= 46340,
            w as int >= 0,
            w as int
                == _carina_spec_solve::fizzbuzz_numeric_sum(
                    ((c - 1) as nat)
                ) as int,
            w as int <= 46340 * (c as int - 1),
    {
        assert(c as int <= n as int);
        assert(n as int <= 46340);
        assert(c as int <= 46340);

        if c % 3 != 0 && c % 5 != 0 {
            assert(
                w as int + c as int
                    <= 46340 * (c as int - 1) + c as int
            );

            assert(
                46340 * (c as int - 1) + c as int
                    <= 46340 * c as int
            );

            assert(
                46340 * c as int <= 2147395600
            );

            w += c;
        }

        assert(
            w as int <= 46340 * c as int
        );

        assert(
            _carina_spec_solve::is_numeric_item(c as int)
                == (c % 3 != 0 && c % 5 != 0)
        );

        assert(
            w as int
                == _carina_spec_solve::fizzbuzz_numeric_sum(c as nat) as int
        ) by {
            reveal(_carina_spec_solve::fizzbuzz_numeric_sum);
        }
    }

    return w;
}

mod _carina_spec_solve {
    use super::*;

    pub open spec fn valid_input(n: int) -> bool {
        1 <= n && n <= 46340
    }

    pub open spec fn is_fizzbuzz(i: int) -> bool {
        i > 0 && i % 3 == 0 && i % 5 == 0
    }

    pub open spec fn is_fizz(i: int) -> bool {
        i > 0
            && !(i % 3 == 0 && i % 5 == 0)
            && i % 3 == 0
    }

    pub open spec fn is_buzz(i: int) -> bool {
        i > 0
            && !(i % 3 == 0 && i % 5 == 0)
            && !(i % 3 == 0)
            && i % 5 == 0
    }

    pub open spec fn is_numeric_item(i: int) -> bool {
        i > 0 && i % 3 != 0 && i % 5 != 0
    }

    pub open spec fn fizzbuzz_numeric_sum(n: nat) -> nat
        decreases n
    {
        if n == 0 {
            0
        } else {
            fizzbuzz_numeric_sum((n - 1) as nat)
                + if is_numeric_item(n as int) {
                    n
                } else {
                    0
                }
        }
    }

    pub open spec fn decimal_digits(n: nat) -> Seq<u8>
        decreases n
    {
        if n < 10 {
            seq![(n + 48) as u8]
        } else {
            decimal_digits(n / 10)
                .push(((n % 10) + 48) as u8)
        }
    }

    pub open spec fn output_bytes(n: nat) -> Seq<u8> {
        decimal_digits(fizzbuzz_numeric_sum(n)).push(10u8)
    }

    pub open spec fn correct_output(n: int, out: Seq<u8>) -> bool {
        valid_input(n) && out == output_bytes(n as nat)
    }
}

}
