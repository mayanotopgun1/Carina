DIR_INCLUDE=-I ../src_ctrl -I ../src_main -I ../lib
src=main.o io.o controller.o modeImpl.o
lib=startup.o BSPInit.o 1553b.o
upload: XCC = /opt/rtems-4.6/bin/sparc-rtems-gcc

io.o: ../src_main/io.c
	$(XCC) -c -O2 -gdwarf-2 -mcpu=v8 $(DIR_INCLUDE) ../src_main/io.c
main.o: ../src_main/main.c
	$(XCC) -c -O2 -gdwarf-2 -mcpu=v8 $(DIR_INCLUDE) ../src_main/main.c
controller.o: ../src_ctrl/controller.c
	$(XCC) -c -O2 -gdwarf-2 -mcpu=v8 $(DIR_INCLUDE) ../src_ctrl/controller.c
modeImpl.o: ../src_ctrl/modeImpl.c
	$(XCC) -c -O2 -gdwarf-2 -mcpu=v8 $(DIR_INCLUDE) ../src_ctrl/modeImpl.c

upload: $(src)
	cp ../lib/*.o ./
	$(XCC) $(lib) $(src) -gdwarf-2 $(DIR_INCLUDE) -nostdlib -nostartfiles -N -L -v -Wl -Wall -TLinkcmds -Ttext=0x40000000  -lm -lc -lgcc
	rm -rf *.o

clean:
	rm -rf *.o *.out 
