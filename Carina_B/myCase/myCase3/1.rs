fn max_product_subarray(xs: &[i64]) -> Option<i64> {
    if xs.is_empty() {
        return None;
    }

    let mut min_end_here = xs[0];
    let mut max_end_here = xs[0];
    let mut best_so_far = xs[0];

    for &num in &xs[1..] {
        let temp = max_end_here * num;

        max_end_here = num
            .max(temp)
            .max(min_end_here * num);

        min_end_here = num
            .min(temp)
            .min(min_end_here * num);

        // Update the global maximum in every iteration
        best_so_far = best_so_far.max(max_end_here);
    }

    Some(best_so_far)
}