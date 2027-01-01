/* Drive vecx one instruction at a time and record the VIA accesses of the CPU.
 */

#include <stdint.h>

#include "e6809.h"
#include "osint.h"
#include "vecx.h"
#include "vecx_psg.h"

enum { ACCESSES = 1 << 20, SAMPLES = 1 << 12, WRITE = 1 << 8 };

/* The layout of e6809_serialize. */
typedef struct {
  unsigned x, y, u, s, pc, a, b, dp, cc, irq;
} registers_t;

extern unsigned char vecx_ram[1024];

/* Address << 16 | WRITE for a write | value. */
uint32_t accesses[ACCESSES];
registers_t registers;
static unsigned count;
static int clearing;
static int16_t samples[2 * SAMPLES];
static unsigned char (*bus_read)(unsigned);
static void (*bus_write)(unsigned, unsigned char);

void osint_render(void) {}
void vecx_snd_push(unsigned samps) { (void)samps; }

static void record(unsigned address, unsigned value) {
  if ((address & 0xf000) == 0xd000 && count < ACCESSES)
    accesses[count++] = address << 16 | value;
}

static unsigned char on_read(unsigned address) {
  unsigned char value = bus_read(address);
  record(address, value);
  return value;
}

/* The 6809 reads the byte CLR writes. vecx omits that read. */
static void on_write(unsigned address, unsigned char value) {
  if (clearing)
    on_read(address);
  record(address, WRITE | value);
  bus_write(address, value);
}

static void snapshot(void) {
  e6809_serialize((char *)&registers);
  registers.pc &= 0xffff;
}

int host_reset(void) {
  if (e6809_statesz() != sizeof registers)
    return -1;
  vecx_snd_set_buffer(samples);
  vecx_reset();
  vecx_psg_io_wr(0xff);
  bus_read = e6809_read8;
  bus_write = e6809_write8;
  e6809_read8 = on_read;
  e6809_write8 = on_write;
  snapshot();
  return 0;
}

/* Whether the VIA requests an interrupt that the I flag allows. */
static int interrupted(void) {
  return !(registers.cc & 0x10) && (bus_read(0xd00d) & 0x80);
}

/* Run to the stop address. Return the number of accesses, -1 past a limit or
 * -2 at an interrupt. */
int host_run(unsigned stop, unsigned limit) {
  count = 0;
  do {
    unsigned char opcode = bus_read(registers.pc);
    if (interrupted())
      return -2;
    clearing = opcode == 0x0f || opcode == 0x6f || opcode == 0x7f;
    vecx_emu(1);
    snapshot();
  } while (registers.pc != stop && --limit && count < ACCESSES);
  return registers.pc == stop && count < ACCESSES ? (int)count : -1;
}

void host_psg(uint8_t *out) {
  psg_t state;
  vecx_psg_state_save(&state);
  for (int i = 0; i < 16; i++)
    out[i] = state.reg[i];
}
