#include "sys.h"
#include "io.h"
#include "controller.h"

void AppTask1(void)
{
	QuerySensorData();

	controller_step();

	SendCmdData();

	/* 遥控解码执行 */
	if (*ADDR_TC_CTRL == 0x1)
	{
		*ADDR_TC_CTRL = 0;
		ParseTcData(ADDR_TC_DATA);
	}

	/* 遥测打包发送 */
	PakTmData(ADDR_TM_DATA);
	*ADDR_TM_CTRL = 0x1;

	return;
}

void AppTask2(void)
{
	return;
}

void AppTask3(void)
{
	return;
}

void AppTask4(void)
{
	return;
}

void AppLoopTask(void)
{
	return;
}

void AppInit(void)
{
	InitIO();
	controller_initialize();
	Interrupt_Initializes(0x1);

	return;
}

