static uint32_T controller_checkSafe(real_T x, uint32_T c, real_T t)
{
    uint32_T y;
    if (x < t) {
        y = c + 1U;
        if (x < c) {
            y = MAX_uint32_T;
        }
    } else {
        y = 0U;
    }
    return y;
}