#include "provisiond_guard.h"
#include <lean/lean.h>
#include <stdlib.h>
#include <string.h>

extern void lean_initialize_runtime_module(void);
extern void lean_finalize_thread(void);
extern lean_obj_res initialize_provisiond_GuardFfi(uint8_t builtin);
extern lean_obj_res provisiond_lean_eval(lean_obj_arg input);
extern uint8_t provisiond_lean_panic(uint8_t value);

uint32_t provisiond_guard_start(void) {
    const char *panic = getenv("LEAN_ABORT_ON_PANIC");
    if (!panic || strcmp(panic, "1") != 0) {
        return PROVISIOND_GUARD_PANIC_SETTING;
    }

    /* This also creates the calling thread's heap. lean_initialize_thread is for later threads:
       a call here would replace that heap on a small-allocator runtime. */
    lean_initialize_runtime_module();
    lean_object *init = initialize_provisiond_GuardFfi(1);
    if (!lean_io_result_is_ok(init)) {
        lean_dec(init);
        lean_finalize_thread();
        return PROVISIOND_GUARD_INIT_FAILED;
    }
    lean_dec(init);
    lean_io_mark_end_initialization();
    return PROVISIOND_GUARD_OK;
}

void provisiond_guard_stop(void) {
    lean_finalize_thread();
}

uint32_t provisiond_guard_eval(const uint8_t *input, size_t len,
                               uint8_t **output, size_t *output_len) {
    if (output) {
        *output = NULL;
    }
    if (output_len) {
        *output_len = 0;
    }
    if (!output || !output_len) {
        return PROVISIOND_GUARD_MALFORMED;
    }
    if (len > PROVISIOND_GUARD_MAX_INPUT) {
        return PROVISIOND_GUARD_BOUNDS;
    }
    if (!input || len < PROVISIOND_GUARD_MIN_FRAME) {
        return PROVISIOND_GUARD_MALFORMED;
    }

    lean_object *bytes = lean_alloc_sarray(1, len, len);
    memcpy(lean_sarray_cptr(bytes), input, len);
    lean_object *result = provisiond_lean_eval(bytes);
    size_t size = lean_sarray_size(result);
    if (size < PROVISIOND_GUARD_MIN_FRAME || size > PROVISIOND_GUARD_MAX_OUTPUT) {
        lean_dec(result);
        return PROVISIOND_GUARD_OUTPUT_INVALID;
    }

    uint8_t *copy = malloc(size);
    if (!copy) {
        lean_dec(result);
        return PROVISIOND_GUARD_ALLOCATION_FAILED;
    }
    memcpy(copy, lean_sarray_cptr(result), size);
    lean_dec(result);
    *output = copy;
    *output_len = size;
    return PROVISIOND_GUARD_OK;
}

void provisiond_guard_free(uint8_t *output) {
    free(output);
}

uint8_t provisiond_guard_panic_probe(void) {
    return provisiond_lean_panic(0);
}
