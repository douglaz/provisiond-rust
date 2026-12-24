#ifndef PROVISIOND_GUARD_H
#define PROVISIOND_GUARD_H

#include <stddef.h>
#include <stdint.h>

#define PROVISIOND_GUARD_MIN_FRAME 6u
#define PROVISIOND_GUARD_MAX_INPUT 1048576u
#define PROVISIOND_GUARD_MAX_OUTPUT 1048576u

enum provisiond_guard_status {
    PROVISIOND_GUARD_OK = 0,
    PROVISIOND_GUARD_MALFORMED = 1,
    PROVISIOND_GUARD_BOUNDS = 2,
    PROVISIOND_GUARD_PANIC_SETTING = 3,
    PROVISIOND_GUARD_INIT_FAILED = 4,
    PROVISIOND_GUARD_ALLOCATION_FAILED = 5,
    PROVISIOND_GUARD_OUTPUT_INVALID = 6
};

/* Initialize once, evaluate and finalize on the same dedicated OS owner thread. */
uint32_t provisiond_guard_start(void);
void provisiond_guard_stop(void);

/* Borrow input for the call. On success, transfer one allocated byte buffer.
   Free that buffer with provisiond_guard_free on the owner thread.
   Error outputs are empty (*output = NULL, *output_len = 0 when non-null).
   Null output storage, null input, short frames (< 6 B), or oversized frames
   (> 1 MiB) are refused before allocating any Lean object. */
uint32_t provisiond_guard_eval(const uint8_t *input, size_t len,
                               uint8_t **output, size_t *output_len);
void provisiond_guard_free(uint8_t *output);
uint8_t provisiond_guard_panic_probe(void);

#endif
