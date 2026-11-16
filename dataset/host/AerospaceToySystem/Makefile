CC = gcc
CFLAGS ?= -O2 -g -std=c99 -Wall -Wextra
CPPFLAGS += -I../../AerospaceToySystem/src_ctrl
LDLIBS += -lm

CTRL_DIR := ../../AerospaceToySystem/src_ctrl
SOURCES := main.c $(CTRL_DIR)/controller.c $(CTRL_DIR)/modeImpl.c
HEADERS := $(wildcard $(CTRL_DIR)/*.h)
TARGET := build/controller_demo

.PHONY: all run clean

all: $(TARGET)

$(TARGET): $(SOURCES) $(HEADERS) Makefile
	mkdir -p build
	$(CC) $(CPPFLAGS) $(CFLAGS) $(LDFLAGS) $(SOURCES) $(LDLIBS) -o $@

run: $(TARGET)
	./$(TARGET)

clean:
	rm -f $(TARGET)
