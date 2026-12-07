#![verifier::loop_isolation(false)]
use vstd::prelude::*;

verus! {
// Try AtCoder
// author: Leonardone @ NEETSDKASU

const MOD: i64 = 1_000_000_0007;

           
                                  
                                  
                              
                             
                                             
                                           
    
                             
                        
    
                 
               
               
               
               
    
                           
                         
                                
                                            
         
     
    
                        
 

fn pow(v: i64, p: usize) -> (result: i64) 
requires
    0 <= v,
    v < _carina_spec_pow::MOD(),
ensures
    (result as int) == _carina_spec_pow::int_pow(v as int, p as nat) % _carina_spec_pow::MOD(),
    0 <= result < _carina_spec_pow::MOD(),
decreases p,
{
    if p == 0 {
        1
    } else if p % 2 == 1 {
        proof {
            let prev_spec = _carina_spec_pow::int_pow(v as int, (p - 1) as nat) % _carina_spec_pow::MOD();
            assert(0 <= prev_spec < _carina_spec_pow::MOD());
            assert((v as int) * prev_spec >= 0) by (nonlinear_arith)
                requires 0 <= v, 0 <= prev_spec;
            assert((v as int) * prev_spec < _carina_spec_pow::MOD() * _carina_spec_pow::MOD()) by (nonlinear_arith)
                requires 0 <= v < _carina_spec_pow::MOD(), 0 <= prev_spec < _carina_spec_pow::MOD();
            assert(_carina_spec_pow::MOD() * _carina_spec_pow::MOD() <= 0x7fff_ffff_ffff_ffff) by (nonlinear_arith);
        }
        v * pow(v, p - 1) % MOD 
    } else {
        proof {
            assert((v as int) * (v as int) >= 0) by (nonlinear_arith)
                requires 0 <= v;
            assert((v as int) * (v as int) < _carina_spec_pow::MOD() * _carina_spec_pow::MOD()) by (nonlinear_arith)
                requires 0 <= v < _carina_spec_pow::MOD();
            assert(_carina_spec_pow::MOD() * _carina_spec_pow::MOD() <= 0x7fff_ffff_ffff_ffff) by (nonlinear_arith);
        }
        pow(v * v % MOD, p / 2)
    }
}

mod _carina_spec_pow {
use super::*;
pub open spec fn int_pow(v: int, p: nat) -> int
    decreases p
{
    if p == 0 { 1 }
    else { v * int_pow(v, (p - 1) as nat) }
}

pub open spec fn MOD() -> int { 1_000_000_0007 }
}
}

fn main() {
    let mut stdin = String::new();
    std::io::Read::read_to_string(
        &mut std::io::stdin(),
        &mut stdin).unwrap();
    let mut stdin = stdin.split_whitespace();
    let mut get = || stdin.next().unwrap();
    
    let b = get().as_bytes();
    let mut ans = 1_i64;
    
    // 1001001 ->
    //  1001001
    //  1001000
    //  1000***
    //  0******
    
    for i in 0 .. b.len() {
        if b[i] == b'1' {
            let r = b.len()-1-i;
            ans = (ans + pow(2, r+1)) % MOD;
        }
    }
    
    println!("{}", ans);
}
