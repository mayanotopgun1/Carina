#include <stdio.h>

#include "controller.h"

/* Host demo for the controller only; no board registers or 1553B access. */
int main(void)
{
    controller_initialize();

    /* Fixed sample inputs: identity quaternion, zero gyro increments. */
    ctrlInSensorQ[0] = 0.0;
    ctrlInSensorQ[1] = 0.0;
    ctrlInSensorQ[2] = 0.0;
    ctrlInSensorQ[3] = 1.0;
    for (int i = 0; i < 6; ++i) {
        ctrlInSensorGyro[i] = 0.0;
    }
    for (int i = 0; i < 3; ++i) {
        ctrlInCmdOmg[i] = 0.0;
    }
    flgCtrl = 1U;

    puts("step,time_s,mode,Mx,My,Mz");
    for (int step = 0; step < 20; ++step) {
        controller_step();
        printf("%d,%.3f,%d,%.9g,%.9g,%.9g\n",
               step + 1, controller_M->Timing.clockTick0 * 0.064,
               (int)ctrlMode, ctrlOutM[0], ctrlOutM[1], ctrlOutM[2]);
    }

    controller_terminate();
    return 0;
}
