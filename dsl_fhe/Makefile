XCOMP     := xcomp
NBC       := python3 -m xcomp.nbc
EXAMPLES  := examples
include ../make/platform.mk
NPROC     := $(NB_NUM_CPUS)

# Root of the niobium-client checkout (holds vendor/lib/openfhe and the built
# libnbfhetch). dsl_fhe lives directly under it.
NIOBIUM_CLIENT_ROOT ?= $(realpath $(CURDIR)/..)

# Where the instrumented OpenFHE is installed and where the niobium-fhetch
# checkout is. A parent build that vendors this client (niobium-compiler)
# points both at its own trees -- the same knobs the client's root Makefile
# takes -- and the generated CMake honours them. The client's own build leaves
# them at the vendored defaults.
OPENFHE_INSTALL_DIR       ?= $(NIOBIUM_CLIENT_ROOT)/vendor/lib/openfhe
NIOBIUM_CLIENT_FHETCH_DIR ?= $(NIOBIUM_CLIENT_ROOT)/vendor/niobium-fhetch
# Where niobium-openfhe-stack is installed (Fog V2: the recorder and the
# auto-facade live there). Empty by default: the libraries are taken from the
# client's own build, as before.
NIOBIUM_OPENFHE_STACK_DIR ?=
NB_CMAKE_FLAGS := -DNIOBIUM_CLIENT_ROOT=$(NIOBIUM_CLIENT_ROOT) \
                  -DOPENFHE_INSTALL_DIR=$(OPENFHE_INSTALL_DIR) \
                  -DNIOBIUM_CLIENT_FHETCH_DIR=$(NIOBIUM_CLIENT_FHETCH_DIR)
ifneq ($(NIOBIUM_OPENFHE_STACK_DIR),)
NB_CMAKE_FLAGS += -DNIOBIUM_OPENFHE_STACK_DIR=$(NIOBIUM_OPENFHE_STACK_DIR)
endif

# Self-contained examples (simple, fetch-by-similarity, password-retrieval) have
# no external dependencies — they build and run from this repo alone.
#
# By default the optional ml-inference and fhe-NetworkMonitor examples build
# against vendored STUBS, so they too need no external sources. To build them
# with the REAL model/weights — which ship as a separate submission package, not
# vendored here — point SUBMISSION_REPO at a checkout that provides it:
#   make ml-inference SUBMISSION_REPO=/path/to/submission-repo
SUBMISSION_REPO ?=

.PHONY: test-compiler examples fetch-by-similarity simple fhe-network-monitor ml-inference \
       set-membership test-set-membership fraud-flag test-fraud \
       composed-ops test-composed \
       password-retrieval test-simple test-fetch test-nid test-ml test-password test-examples \
       clean help

# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

test-compiler:
	@echo "=== Lexer ==="
	@python3 $(XCOMP)/tests/test_lexer.py
	@echo ""
	@echo "=== Parser ==="
	@python3 $(XCOMP)/tests/test_parser.py
	@echo ""
	@echo "=== Semantic ==="
	@python3 $(XCOMP)/tests/test_semantic.py
	@echo ""
	@echo "=== Codegen ==="
	@python3 $(XCOMP)/tests/test_codegen.py
	@echo ""
	@echo "=== Modules ==="
	@python3 $(XCOMP)/tests/test_modules.py
	@echo ""
	@echo "=== Run metadata ==="
	@python3 $(XCOMP)/tests/test_run_metadata.py
	@echo ""
	@echo "=== Stage schedule ==="
	@python3 $(XCOMP)/tests/test_schedule.py
	@echo ""
	@echo "=== End-to-end: parse examples ==="
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc parse ../$(EXAMPLES)/fetch-by-similarity/shared.niob  > /dev/null
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc parse ../$(EXAMPLES)/fetch-by-similarity/client.niob  > /dev/null
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc parse ../$(EXAMPLES)/fetch-by-similarity/server.niob  > /dev/null
	@echo "  PASS  parse fetch-by-similarity/*.niob"
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc parse ../$(EXAMPLES)/simple/shared.niob  > /dev/null
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc parse ../$(EXAMPLES)/simple/server.niob  > /dev/null
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc parse ../$(EXAMPLES)/simple/client.niob  > /dev/null
	@echo "  PASS  parse simple/*.niob"
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc parse ../$(EXAMPLES)/fhe-NetworkMonitor/shared.niob  > /dev/null
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc parse ../$(EXAMPLES)/fhe-NetworkMonitor/client.niob  > /dev/null
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc parse ../$(EXAMPLES)/fhe-NetworkMonitor/server.niob  > /dev/null
	@echo "  PASS  parse fhe-NetworkMonitor/*.niob"
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc parse ../$(EXAMPLES)/ml-inference-fhe/shared.niob  > /dev/null
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc parse ../$(EXAMPLES)/ml-inference-fhe/client.niob  > /dev/null
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc parse ../$(EXAMPLES)/ml-inference-fhe/server.niob  > /dev/null
	@echo "  PASS  parse ml-inference-fhe/*.niob"
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc parse ../$(EXAMPLES)/password-retrieval/shared.niob  > /dev/null
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc parse ../$(EXAMPLES)/password-retrieval/client.niob  > /dev/null
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc parse ../$(EXAMPLES)/password-retrieval/server.niob  > /dev/null
	@echo "  PASS  parse password-retrieval/*.niob"
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc parse ../$(EXAMPLES)/set-membership/shared.niob  > /dev/null
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc parse ../$(EXAMPLES)/set-membership/client.niob  > /dev/null
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc parse ../$(EXAMPLES)/set-membership/server.niob  > /dev/null
	@echo "  PASS  parse set-membership/*.niob"
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc parse ../$(EXAMPLES)/fraud-flag/shared.niob  > /dev/null
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc parse ../$(EXAMPLES)/fraud-flag/client.niob  > /dev/null
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc parse ../$(EXAMPLES)/fraud-flag/server.niob  > /dev/null
	@echo "  PASS  parse fraud-flag/*.niob"
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc parse ../$(EXAMPLES)/composed-ops/shared.niob  > /dev/null
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc parse ../$(EXAMPLES)/composed-ops/client.niob  > /dev/null
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc parse ../$(EXAMPLES)/composed-ops/server.niob  > /dev/null
	@echo "  PASS  parse composed-ops/*.niob"
	@echo ""
	@echo "=== End-to-end: semantic check ==="
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc check \
		../$(EXAMPLES)/fetch-by-similarity/shared.niob \
		../$(EXAMPLES)/fetch-by-similarity/client.niob \
		../$(EXAMPLES)/fetch-by-similarity/server.niob
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc check \
		../$(EXAMPLES)/simple/shared.niob \
		../$(EXAMPLES)/simple/client.niob \
		../$(EXAMPLES)/simple/server.niob
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc check \
		../$(EXAMPLES)/fhe-NetworkMonitor/shared.niob \
		../$(EXAMPLES)/fhe-NetworkMonitor/client.niob \
		../$(EXAMPLES)/fhe-NetworkMonitor/server.niob
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc check \
		../$(EXAMPLES)/ml-inference-fhe/shared.niob \
		../$(EXAMPLES)/ml-inference-fhe/client.niob \
		../$(EXAMPLES)/ml-inference-fhe/server.niob
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc check \
		../$(EXAMPLES)/password-retrieval/shared.niob \
		../$(EXAMPLES)/password-retrieval/client.niob \
		../$(EXAMPLES)/password-retrieval/server.niob
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc check \
		../$(EXAMPLES)/set-membership/shared.niob \
		../$(EXAMPLES)/set-membership/client.niob \
		../$(EXAMPLES)/set-membership/server.niob
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc check \
		../$(EXAMPLES)/fraud-flag/shared.niob \
		../$(EXAMPLES)/fraud-flag/client.niob \
		../$(EXAMPLES)/fraud-flag/server.niob
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc check \
		../$(EXAMPLES)/composed-ops/shared.niob \
		../$(EXAMPLES)/composed-ops/client.niob \
		../$(EXAMPLES)/composed-ops/server.niob
	@echo ""
	@echo "All tests passed."

# ---------------------------------------------------------------------------
# Examples
# ---------------------------------------------------------------------------

# Default build: all examples are self-contained (no external-repo dependency).
# ml-inference and fhe-NetworkMonitor build against stub model/assets — they run
# but don't produce real results (real model/weights need the submission; see
# each example's data/README.md). test-examples runs only the examples that
# produce meaningful, verifiable output.
examples: simple fetch-by-similarity ml-inference fhe-network-monitor password-retrieval set-membership fraud-flag composed-ops test-examples

# --- fetch-by-similarity ---

# Support libraries are vendored locally under examples/fetch-by-similarity/support
# (relicensed under the client's Apache-2.0 header) — no external repo needed.
FETCH_SUPPORT := $(EXAMPLES)/fetch-by-similarity/support
FETCH_NB_OUT  := $(EXAMPLES)/fetch-by-similarity/nb_out

fetch-by-similarity:
	@echo "=== Compiling fetch-by-similarity (DSL → C++) ==="
	@mkdir -p $(FETCH_NB_OUT)
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc compile \
		../$(EXAMPLES)/fetch-by-similarity/shared.niob \
		../$(EXAMPLES)/fetch-by-similarity/client.niob \
		../$(EXAMPLES)/fetch-by-similarity/server.niob \
		--outdir ../$(FETCH_NB_OUT)
	@echo ""
	@echo "=== Staging local support libraries ==="
	@cp $(FETCH_SUPPORT)/slot_replication.h   $(FETCH_NB_OUT)/
	@cp $(FETCH_SUPPORT)/slot_replication.cpp $(FETCH_NB_OUT)/
	@cp $(FETCH_SUPPORT)/running_sums.h       $(FETCH_NB_OUT)/
	@cp $(FETCH_SUPPORT)/running_sums.cpp     $(FETCH_NB_OUT)/
	@cp $(FETCH_SUPPORT)/utils.h              $(FETCH_NB_OUT)/
	@echo ""
	@echo "=== Building fetch-by-similarity (C++ → binaries) ==="
	@mkdir -p $(FETCH_NB_OUT)/build
	@cd $(FETCH_NB_OUT)/build && \
		cmake .. $(NB_CMAKE_FLAGS) && \
		$(MAKE) -j$(NPROC) 2>&1
	@echo ""
	@echo "Built binaries in $(FETCH_NB_OUT)/build/"

# --- simple ---

SIMPLE_NB_OUT := $(EXAMPLES)/simple/nb_out

simple:
	@echo "=== Compiling simple (DSL → C++) ==="
	@mkdir -p $(SIMPLE_NB_OUT)
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc compile \
		../$(EXAMPLES)/simple/shared.niob \
		../$(EXAMPLES)/simple/client.niob \
		../$(EXAMPLES)/simple/server.niob \
		--outdir ../$(SIMPLE_NB_OUT)
	@echo ""
	@echo "=== Building simple (C++ → binaries) ==="
	@mkdir -p $(SIMPLE_NB_OUT)/build
	@cd $(SIMPLE_NB_OUT)/build && \
		cmake .. $(NB_CMAKE_FLAGS) && \
		$(MAKE) -j$(NPROC) 2>&1
	@echo ""
	@echo "Built binaries in $(SIMPLE_NB_OUT)/build/"

# --- fhe-NetworkMonitor (KitNET anomaly detection) ---
# Self-contained by default: the build needs no external sources, and STUB
# model/dataset assets are generated so it runs end-to-end (not real detection;
# see examples/fhe-NetworkMonitor/assets/README.md). For real detection, set
# SUBMISSION_REPO to a checkout shipping the trained KitNET model + Mirai
# dataset; its assets are then used instead of the stubs.

NID_SUBMISSION := $(SUBMISSION_REPO)/examples/fhe-NetworkMonitor
NID_NB_OUT     := $(EXAMPLES)/fhe-NetworkMonitor/nb_out
NID_ASSETS     := $(CURDIR)/$(EXAMPLES)/fhe-NetworkMonitor/assets

fhe-network-monitor:
	@echo "=== Compiling fhe-NetworkMonitor (DSL → C++) ==="
	@mkdir -p $(NID_NB_OUT)
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc compile \
		../$(EXAMPLES)/fhe-NetworkMonitor/shared.niob \
		../$(EXAMPLES)/fhe-NetworkMonitor/client.niob \
		../$(EXAMPLES)/fhe-NetworkMonitor/server.niob \
		--outdir ../$(NID_NB_OUT)
	@echo ""
ifeq ($(SUBMISSION_REPO),)
	@echo "=== Generating stub KitNET model + dataset (self-contained build) ==="
	@python3 $(EXAMPLES)/fhe-NetworkMonitor/assets/make_stub_assets.py TOY
else
	@echo "=== Staging real KitNET assets from submission ==="
	@mkdir -p $(NID_ASSETS)/models $(NID_ASSETS)/datasets
	@cp -r $(NID_SUBMISSION)/assets/models/.    $(NID_ASSETS)/models/    2>/dev/null || true
	@cp -r $(NID_SUBMISSION)/assets/datasets/.  $(NID_ASSETS)/datasets/  2>/dev/null || true
endif
	@echo ""
	@echo "=== Building fhe-NetworkMonitor (C++ → binaries) ==="
	@mkdir -p $(NID_NB_OUT)/build
	@cd $(NID_NB_OUT)/build && \
		cmake .. $(NB_CMAKE_FLAGS) && \
		$(MAKE) -j$(NPROC) 2>&1
	@echo ""
	@echo "Built binaries in $(NID_NB_OUT)/build/"

# --- ml-inference-fhe ---
# Self-contained by default: builds against a STUB MLP model (mlp_openfhe.{h,cpp})
# and stub zero-weights, so no external/private repo is needed. The output is not
# real inference (see examples/ml-inference-fhe/data/README.md). For real results,
# set SUBMISSION_REPO to a checkout that ships the HEIR model + trained
# weights; its submission sources/weights then take precedence over the stub.

ML_SUBMISSION := $(SUBMISSION_REPO)/examples/ml-inference-fhe/submission
ML_NB_OUT     := $(EXAMPLES)/ml-inference-fhe/nb_out
ML_LOCAL_SRCS := $(realpath $(CURDIR)/$(EXAMPLES)/ml-inference-fhe)
ML_DATA_DIR   := $(CURDIR)/$(EXAMPLES)/ml-inference-fhe/data

ml-inference:
	@echo "=== Compiling ml-inference-fhe (DSL → C++) ==="
	@mkdir -p $(ML_NB_OUT)
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc compile \
		../$(EXAMPLES)/ml-inference-fhe/shared.niob \
		../$(EXAMPLES)/ml-inference-fhe/client.niob \
		../$(EXAMPLES)/ml-inference-fhe/server.niob \
		--outdir ../$(ML_NB_OUT)
	@echo ""
ifeq ($(SUBMISSION_REPO),)
	@echo "=== Generating stub MLP weights (self-contained build) ==="
	@python3 $(EXAMPLES)/ml-inference-fhe/data/make_stub_weights.py $(ML_DATA_DIR)
endif
	@echo ""
	@echo "=== Building ml-inference-fhe (C++ → binaries) ==="
	@mkdir -p $(ML_NB_OUT)/build
	@cd $(ML_NB_OUT)/build && \
		cmake .. $(NB_CMAKE_FLAGS) \
		         -DLOCAL_SRC_DIR=$(ML_LOCAL_SRCS) \
		         $(if $(SUBMISSION_REPO),-DSUBMISSION_DIR=$(ML_SUBMISSION),) && \
		$(MAKE) -j$(NPROC) 2>&1
	@echo ""
	@echo "Built binaries in $(ML_NB_OUT)/build/"

# --- password-retrieval ---

PWD_NB_OUT := $(EXAMPLES)/password-retrieval/nb_out

# --- set-membership (private name matching) ---

SETM_NB_OUT := $(EXAMPLES)/set-membership/nb_out

set-membership:
	@echo "=== Compiling set-membership (DSL → C++) ==="
	@mkdir -p $(SETM_NB_OUT)
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc compile \
		../$(EXAMPLES)/set-membership/shared.niob \
		../$(EXAMPLES)/set-membership/client.niob \
		../$(EXAMPLES)/set-membership/server.niob \
		--outdir ../$(SETM_NB_OUT)
	@echo ""
	@echo "=== Building set-membership (C++ → binaries) ==="
	@mkdir -p $(SETM_NB_OUT)/build
	@cd $(SETM_NB_OUT)/build && \
		cmake .. $(NB_CMAKE_FLAGS) && \
		$(MAKE) -j$(NPROC) 2>&1
	@echo ""
	@echo "Built binaries in $(SETM_NB_OUT)/build/"

# --- fraud-flag (private card-number set membership) ---

FRAUD_NB_OUT := $(EXAMPLES)/fraud-flag/nb_out

fraud-flag:
	@echo "=== Compiling fraud-flag (DSL → C++) ==="
	@mkdir -p $(FRAUD_NB_OUT)
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc compile \
		../$(EXAMPLES)/fraud-flag/shared.niob \
		../$(EXAMPLES)/fraud-flag/client.niob \
		../$(EXAMPLES)/fraud-flag/server.niob \
		--outdir ../$(FRAUD_NB_OUT)
	@echo ""
	@echo "=== Building fraud-flag (C++ → binaries) ==="
	@mkdir -p $(FRAUD_NB_OUT)/build
	@cd $(FRAUD_NB_OUT)/build && \
		cmake .. $(NB_CMAKE_FLAGS) && \
		$(MAKE) -j$(NPROC) 2>&1
	@echo ""
	@echo "Built binaries in $(FRAUD_NB_OUT)/build/"

# --- composed-ops (modules: composes the simple module) ---
# `use simple` in its sources is resolved through the module search path;
# nbc searches the inputs' parent directory (examples/) by default, which is
# where examples/simple/*.niob declare `module simple`.

COMPOSED_NB_OUT := $(EXAMPLES)/composed-ops/nb_out

composed-ops:
	@echo "=== Compiling composed-ops (DSL → C++, imports module simple) ==="
	@mkdir -p $(COMPOSED_NB_OUT)
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc compile \
		../$(EXAMPLES)/composed-ops/shared.niob \
		../$(EXAMPLES)/composed-ops/client.niob \
		../$(EXAMPLES)/composed-ops/server.niob \
		--outdir ../$(COMPOSED_NB_OUT)
	@echo ""
	@echo "=== Building composed-ops (C++ → binaries) ==="
	@mkdir -p $(COMPOSED_NB_OUT)/build
	@cd $(COMPOSED_NB_OUT)/build && \
		cmake .. $(NB_CMAKE_FLAGS) && \
		$(MAKE) -j$(NPROC) 2>&1
	@echo ""
	@echo "Built binaries in $(COMPOSED_NB_OUT)/build/"

password-retrieval:
	@echo "=== Compiling password-retrieval (DSL → C++) ==="
	@mkdir -p $(PWD_NB_OUT)
	@cd $(XCOMP) && PYTHONPATH=.. python3 -m xcomp.nbc compile \
		../$(EXAMPLES)/password-retrieval/shared.niob \
		../$(EXAMPLES)/password-retrieval/client.niob \
		../$(EXAMPLES)/password-retrieval/server.niob \
		--outdir ../$(PWD_NB_OUT)
	@echo ""
	@echo "=== Building password-retrieval (C++ → binaries) ==="
	@mkdir -p $(PWD_NB_OUT)/build
	@cd $(PWD_NB_OUT)/build && \
		cmake .. $(NB_CMAKE_FLAGS) && \
		$(MAKE) -j$(NPROC) 2>&1
	@echo ""
	@echo "Built binaries in $(PWD_NB_OUT)/build/"

# ---------------------------------------------------------------------------
# End-to-end tests (run the built binaries)
# ---------------------------------------------------------------------------

LD_LIB_PATH := $(if $(NIOBIUM_OPENFHE_STACK_DIR),$(NIOBIUM_OPENFHE_STACK_DIR)/lib:$(NIOBIUM_OPENFHE_STACK_DIR)/lib64:)$(OPENFHE_INSTALL_DIR)/lib:$(NIOBIUM_CLIENT_ROOT)/build/vendor/niobium-fhetch:$(NIOBIUM_CLIENT_ROOT)/build/_deps/niobium-fhetch-build:$(NIOBIUM_CLIENT_FHETCH_DIR)/build:$(NIOBIUM_CLIENT_ROOT)/build/_deps/yaml_cpp-build

# @hardware server stages replay via the cooperative path, which spawns the
# fhetch_driver helper. It's built alongside niobium-fhetch's tests. Export
# NBCC_FHETCH_DRIVER so the client library finds it without relying on PATH.
NBCC_FHETCH_DRIVER ?= $(NIOBIUM_CLIENT_FHETCH_DIR)/build/tests/fhetch_driver/fhetch_driver
export NBCC_FHETCH_DRIVER

test-simple: simple
	@echo ""
	@echo "=== Testing simple (end-to-end) ==="
	@cd $(SIMPLE_NB_OUT)/build && \
		export LD_LIBRARY_PATH=$(LD_LIB_PATH) && \
		rm -rf io *_workload_* fhetch_driver_source_* && \
		echo "  key_generation..." && ./key_generation 0 3 && \
		echo "  encrypt (a=3, b=5)..." && ./encrypt 0 3.0 5.0 && \
		echo "  ADD (3+5=8)..." && ./compute 0 0 0.0 --no-ring-dim-check && ./decrypt_verify 0 8.0 && \
		echo "  PASS  ADD" && \
		echo "  MUL (3*5=15)..." && ./compute 0 1 0.0 --no-ring-dim-check && ./decrypt_verify 0 15.0 && \
		echo "  PASS  MUL" && \
		echo "  ADDI (3+2=5)..." && ./compute 0 15 2.0 --no-ring-dim-check && ./decrypt_verify 0 5.0 && \
		echo "  PASS  ADDI" && \
		echo "  SUBI (3-2=1)..." && ./compute 0 16 2.0 --no-ring-dim-check && ./decrypt_verify 0 1.0 && \
		echo "  PASS  SUBI" && \
		echo "  MULI (3*2=6)..." && ./compute 0 17 2.0 --no-ring-dim-check && ./decrypt_verify 0 6.0 && \
		echo "  PASS  MULI" && \
		echo "  MUL_MUL ((3*5)*3=45)..." && ./compute 0 2 0.0 --no-ring-dim-check && ./decrypt_verify 0 45.0 && \
		echo "  PASS  MUL_MUL" && \
		echo "  ADD_MUL ((3+5)*3=24)..." && ./compute 0 3 0.0 --no-ring-dim-check && ./decrypt_verify 0 24.0 && \
		echo "  PASS  ADD_MUL" && \
		echo "  ADD_ADD ((3+5)+3=11)..." && ./compute 0 5 0.0 --no-ring-dim-check && ./decrypt_verify 0 11.0 && \
		echo "  PASS  ADD_ADD" && \
		echo "  replay with NEW inputs (re-encrypt a=4 b=7, replay ADD trace -> 11)..." && \
		python3 $(CURDIR)/tools/verify_replay_integrity.py snapshot compute_workload_size_0_operation_0 && \
		sleep 1.1 && ./encrypt 0 4.0 7.0 && \
		./compute 0 0 0.0 --no-ring-dim-check && ./decrypt_verify 0 11.0 && \
		echo "  PASS  record-once / replay-with-new-inputs (refresh_stale_inputs)" && \
		python3 $(CURDIR)/tools/verify_replay_integrity.py verify compute_workload_size_0_operation_0 && \
		rm -rf io && \
		echo "" && echo "All simple tests passed."

test-fetch: fetch-by-similarity
	@echo ""
	@echo "=== Testing fetch-by-similarity (end-to-end, toy instance) ==="
	@cd $(EXAMPLES)/fetch-by-similarity && \
		export LD_LIBRARY_PATH=$(LD_LIB_PATH) && \
		rm -rf *_workload_* fhetch_driver_source_* && \
		python3 harness/run.py 0 --seed 42 --no-ring-dim-check && \
		echo "" && \
		echo "=== Replay run with a REGENERATED query (cache hit — zero FHE" && \
		echo "=== ops; refresh_stale_inputs reloads the new query into the" && \
		echo "=== recorded trace; seed 21 matches different rows than seed 42)" && \
		python3 $(CURDIR)/tools/verify_replay_integrity.py snapshot encrypted_compute_workload_size_0 && \
		python3 harness/generate_query.py 0 --seed 21 && \
		python3 harness/cleartext_impl.py 0 && \
		sleep 1.1 && \
		nb_out/build/encode_encrypt_query 0 && \
		nb_out/build/encrypted_compute 0 --no-ring-dim-check && \
		python3 $(CURDIR)/tools/verify_replay_integrity.py verify encrypted_compute_workload_size_0 && \
		nb_out/build/decrypt_decode 0 && \
		nb_out/build/postprocess 0 && \
		python3 harness/verify_result.py datasets/toy/expected.bin io/toy/results.bin && \
		echo "  PASS  record-once / replay-with-new-query verified (15 new payloads)"
	@echo ""
	@echo "All fetch-by-similarity tests passed."

test-nid: fhe-network-monitor
	@echo ""
	@echo "=== Testing fhe-NetworkMonitor (build + keygen + encrypt + inference, toy) ==="
	@cd $(NID_NB_OUT)/build && \
		export LD_LIBRARY_PATH=$(LD_LIB_PATH) && \
		test -L assets || ln -sf ../../assets assets && \
		rm -rf *_workload_* fhetch_driver_source_* && \
		echo "  keygen..." && ./keygen 0 && \
		echo "  encrypt..." && ./encrypt 0 && \
		echo "  inference..." && ./inference 0 --no-ring-dim-check && \
		echo "  PASS  keygen+encrypt+inference (Toy)"
	@echo ""
	@echo "All fhe-NetworkMonitor tests passed."

test-ml: ml-inference
	@echo ""
	@echo "=== Testing ml-inference-fhe (build + keygen + encrypt + compute, single) ==="
	@cd $(ML_NB_OUT)/build && \
		export LD_LIBRARY_PATH=$(LD_LIB_PATH) && \
		export ML_WEIGHT_DIR=$(if $(SUBMISSION_REPO),$(ML_SUBMISSION)/data,$(ML_DATA_DIR)) && \
		rm -rf *_workload_* fhetch_driver_source_* && \
		mkdir -p datasets/single/intermediate && \
		test -s datasets/single/intermediate/test_pixels.txt || \
			python3 -c "print(' '.join(['0.000000']*784))" > datasets/single/intermediate/test_pixels.txt && \
		echo "  keygen..." && ./key_generation 0 && \
		echo "  encrypt..." && ./encode_encrypt_input 0 && \
		echo "  compute..." && ./encrypted_compute 0 0 --no-ring-dim-check && \
		echo "  PASS  keygen+encrypt+compute (Single)"
	@echo ""
	@echo "All ml-inference-fhe tests passed."

test-password: password-retrieval
	@echo ""
	@echo "=== Testing password-retrieval (end-to-end) ==="
	@cd $(PWD_NB_OUT)/build && \
		export LD_LIBRARY_PATH=$(LD_LIB_PATH) && \
		rm -rf io *_workload_* fhetch_driver_source_* && \
		echo "  keygen..." && ./key_generation 0 && \
		echo "  setup record (answers: 7,3,9,1,5 pw: 42)..." && ./setup_record 0 && \
		echo "  submit correct answers (7,3,9,1,5)..." && ./submit_query 0 && \
		echo "  verify..." && ./verify 0 && \
		echo "  decrypt (expect ≈ 42)..." && ./decrypt_result 0 42.0 && \
		echo "  PASS  correct answers → password retrieved" && \
		echo "  submit wrong answers (7,3,9,1,8)..." && ./submit_query 0 7.0 3.0 9.0 1.0 8.0 && \
		echo "  verify..." && ./verify 0 && \
		echo "  decrypt (expect ≈ 0)..." && ./decrypt_result 0 0.0 && \
		echo "  PASS  wrong answers → password hidden" && \
		echo "  cleartext reference pipeline (generated ground truth)..." && \
		rm -rf io && \
		./setup_record_ref 0 && ./submit_query_ref 0 && ./verify_ref 0 && \
		./decrypt_result_ref 0 42.0 && \
		echo "  PASS  reference pipeline → exact 42" && \
		rm -rf io && \
		echo "" && echo "All password-retrieval tests passed."

test-set-membership: set-membership
	@echo ""
	@echo "=== Testing set-membership (end-to-end) ==="
	@cd $(EXAMPLES)/set-membership && \
		export LD_LIBRARY_PATH=$(LD_LIB_PATH) && \
		rm -rf io *_workload_* fhetch_driver_source_* && \
		B=nb_out/build && \
		echo "  exact: query 'James Smith' (in dataset)..." && \
		python3 harness/encode_names.py 0 --query "James Smith" && \
		$$B/key_generation 0 && $$B/encrypt_query 0 && $$B/compute 0 --no-ring-dim-check && \
		$$B/decrypt_verify 0 1.0 && \
		echo "  PASS  exact match → score ≈ 1" && \
		echo "  exact: query 'Zelda Quixote' (not in dataset)..." && \
		rm -rf *_workload_* fhetch_driver_source_* && \
		python3 harness/encode_names.py 0 --query "Zelda Quixote" && \
		$$B/encrypt_query 0 && $$B/compute 0 --no-ring-dim-check && \
		$$B/decrypt_verify 0 0.0 && \
		echo "  PASS  no match → score ≈ 0" && \
		echo "  soundex: fuzzy query 'Robbrt Johnson' (10 'Robert *' collisions)..." && \
		rm -rf *_workload_* fhetch_driver_source_* && \
		python3 harness/encode_names.py 1 --query "Robbrt Johnson" && \
		$$B/key_generation 1 && $$B/encrypt_query 1 && $$B/compute 1 --no-ring-dim-check && \
		$$B/decrypt_verify 1 10.0 && \
		echo "  PASS  soundex fuzzy match → score ≈ 10" && \
		echo "  cleartext reference pipeline (generated ground truth)..." && \
		$$B/encrypt_query_ref 1 && $$B/compute_ref 1 && $$B/decrypt_verify_ref 1 10.0 && \
		echo "  PASS  reference pipeline agrees (score ≈ 10)" && \
		rm -rf io *_workload_* fhetch_driver_source_* && \
		echo "" && echo "All set-membership tests passed."

test-fraud: fraud-flag
	@echo ""
	@echo "=== Testing fraud-flag (end-to-end, toy profile, 5000 cards) ==="
	@cd $(EXAMPLES)/fraud-flag && \
		export LD_LIBRARY_PATH=$(LD_LIB_PATH) && \
		rm -rf io *_workload_* fhetch_driver_source_* && \
		B=nb_out/build && \
		echo "  flagged card (expect 1)..." && \
		python3 harness/encode_cards.py 0 --query-flagged 1234 && \
		$$B/key_generation 0 && $$B/encrypt_card 0 && $$B/check_card 0 --no-ring-dim-check && \
		$$B/decrypt_verify 0 1.0 && \
		echo "  PASS  flagged card → score ≈ 1" && \
		echo "  clean card (expect 0)..." && \
		rm -rf *_workload_* fhetch_driver_source_* && \
		python3 harness/encode_cards.py 0 --query-card 9999888877776666 && \
		$$B/encrypt_card 0 && $$B/check_card 0 --no-ring-dim-check && \
		$$B/decrypt_verify 0 0.0 && \
		echo "  PASS  clean card → score ≈ 0" && \
		echo "  cleartext reference pipeline (generated ground truth)..." && \
		$$B/encrypt_card_ref 0 && $$B/check_card_ref 0 && \
		$$B/decrypt_verify_ref 0 0.0 && \
		echo "  PASS  reference pipeline agrees" && \
		rm -rf io *_workload_* fhetch_driver_source_* && \
		echo "" && echo "All fraud-flag tests passed."

# simple's stages were imported into this program (simple_* binaries), so
# the keys, inputs and the verification come from them; only compute_pair is
# composed_ops' own. a=3, b=5: ADD+MUL = 8+15 = 23, MUL+MUL = 30.
test-composed: composed-ops
	@echo ""
	@echo "=== Testing composed-ops (modules: simple's stages + compute_pair) ==="
	@cd $(COMPOSED_NB_OUT)/build && \
		export LD_LIBRARY_PATH=$(LD_LIB_PATH) && \
		rm -rf io *_workload_* fhetch_driver_source_* && \
		echo "  simple_key_generation..." && ./simple_key_generation 0 3 && \
		echo "  simple_encrypt (a=3, b=5)..." && ./simple_encrypt 0 3.0 5.0 && \
		echo "  compute_pair ADD+MUL (8+15=23)..." && ./compute_pair 0 0 1 --no-ring-dim-check && \
		./simple_decrypt_verify 0 23.0 && \
		echo "  PASS  ADD+MUL across modules" && \
		echo "  compute_pair MUL+MUL (15+15=30)..." && ./compute_pair 0 1 1 --no-ring-dim-check && \
		./simple_decrypt_verify 0 30.0 && \
		echo "  PASS  MUL+MUL across modules" && \
		echo "  simple_compute ADD (imported stage, 3+5=8)..." && ./simple_compute 0 0 0.0 --no-ring-dim-check && \
		./simple_decrypt_verify 0 8.0 && \
		echo "  PASS  imported stage runs under its own name" && \
		rm -rf io *_workload_* fhetch_driver_source_* && \
		echo "" && echo "All composed-ops tests passed."

test-examples: test-simple test-fetch test-password test-set-membership test-fraud test-composed
	@echo ""
	@echo "All example tests passed."

# ---------------------------------------------------------------------------
# Maintenance
# ---------------------------------------------------------------------------

clean:
	rm -rf $(XCOMP)/nb_out $(XCOMP)/__pycache__ $(XCOMP)/tests/__pycache__
	rm -rf $(FETCH_NB_OUT)/build
	cd $(FETCH_NB_OUT) && \
		find . -maxdepth 1 -type f ! -name utils.h ! -name .gitignore -delete 2>/dev/null; true
	rm -rf $(SIMPLE_NB_OUT)
	rm -rf $(COMPOSED_NB_OUT)
	rm -rf $(SETM_NB_OUT) $(EXAMPLES)/set-membership/io
	rm -rf $(FRAUD_NB_OUT) $(EXAMPLES)/fraud-flag/io
	rm -rf $(NID_NB_OUT)/build
	cd $(NID_NB_OUT) && \
		find . -maxdepth 1 -type f ! -name .gitignore -delete 2>/dev/null; true
	rm -rf $(ML_NB_OUT)/build
	cd $(ML_NB_OUT) && \
		find . -maxdepth 1 -type f ! -name .gitignore -delete 2>/dev/null; true
	rm -rf $(PWD_NB_OUT)/build
	cd $(PWD_NB_OUT) && \
		find . -maxdepth 1 -type f ! -name .gitignore -delete 2>/dev/null; true

help:
	@echo "Targets:"
	@echo "  test-compiler        Run all unit tests + end-to-end checks"
	@echo "  examples             Build all examples and run tests"
	@echo "  simple               Build the simple cipher-ops example"
	@echo "  fetch-by-similarity  Build the fetch-by-similarity example"
	@echo "  fhe-network-monitor  Build the KitNET anomaly detection example"
	@echo "  ml-inference         Build the ML inference example"
	@echo "  password-retrieval   Build the password retrieval example"
	@echo "  test-simple          Run simple example end-to-end tests"
	@echo "  test-fetch           Run fetch-by-similarity end-to-end (toy)"
	@echo "  test-nid             Run fhe-NetworkMonitor end-to-end (toy)"
	@echo "  test-ml              Run ml-inference-fhe end-to-end (single)"
	@echo "  test-password        Run password-retrieval end-to-end (toy)"
	@echo "  test-examples        Run all example end-to-end tests"
	@echo "  clean                Remove generated files"
	@echo "  help                 Show this message"
