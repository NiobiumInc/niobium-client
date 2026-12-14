"""OpenFHE C++ code generator for the nb FHE language.

Translates a checked AST into OpenFHE C++ source files.
Each @stage function produces a separate .cpp file with a main().
"""

from __future__ import annotations
from dataclasses import dataclass, field, fields, is_dataclass
from typing import TextIO
import io
import json

from . import ast_nodes as ast
from .builtins_registry import (
    ENCRYPTED_RETURN_FNS, PLAINTEXT_RETURN_FNS, VECTOR_RETURN_FNS,
)
# Backwards-compatible alias (pre-registry name).
PLAINTEXT_ONLY_FNS = PLAINTEXT_RETURN_FNS
from .semantic import SemanticAnalyzer
from .modules import fqn, base_name, module_of
from .nb_types import Domain


# ---------------------------------------------------------------------------
# Mapping tables
# ---------------------------------------------------------------------------

# nb type -> C++ type string
CPP_TYPE_MAP = {
    "bool": "bool",
    "u8": "uint8_t",
    "u16": "uint16_t",
    "u32": "uint32_t",
    "u64": "uint64_t",
    "i8": "int8_t",
    "i16": "int16_t",
    "i32": "int32_t",
    "i64": "int64_t",
    "f32": "float",
    "f64": "double",
    "string": "std::string",
    "path": "std::filesystem::path",
}

# nb binary operator -> C++ operator (for plaintext operations)
CPP_OP_MAP = {
    "+": "+",
    "-": "-",
    "*": "*",
    "/": "/",
    "%": "%",
    "^": "",  # special-cased: std::pow
    "==": "==",
    "!=": "!=",
    "<": "<",
    ">": ">",
    "<=": "<=",
    ">=": ">=",
    "&&": "&&",
    "||": "||",
    "~=": "==",
    "<<": "<<",
    ">>": ">>",
}

# nb FHE op -> OpenFHE method
FHE_ADD = "EvalAdd"
FHE_SUB = "EvalSub"
FHE_MUL = "EvalMult"
FHE_MUL_NORELIN = "EvalMultNoRelin"
FHE_ROTATE = "EvalRotate"
FHE_RELIN = "RelinearizeInPlace"

# Standard OpenFHE includes
OPENFHE_INCLUDES = [
    "openfhe.h",
    "ciphertext-ser.h",
    "cryptocontext-ser.h",
    "key/key-ser.h",
    "scheme/ckksrns/ckksrns-ser.h",
]

NIOBIUM_INCLUDE = "niobium/compiler.h"

# The CKKS libraries the stages can be generated against. "openfhe" is the
# client's instrumented OpenFHE with the Niobium record/replay instrumentation
# on @hardware stages. "fideslib" is the FIDESlib facade (the same CryptoContext
# method names in namespace fideslib): the client stages run on the host and
# the server stages on the engine FIDESLIB_BACKEND names at run time (cpu,
# cuda, haze); the haze engine records the FHETCH trace itself, so the
# Niobium instrumentation is not generated. The wire files keep OpenFHE's
# serialization in both: the facade exports and imports lbcrypto objects.
BACKENDS = ("openfhe", "fideslib")

# The facade's umbrella header plus the three it leaves out that a split
# program needs: the file serialization of the context and keys, the import
# and export of lbcrypto objects, the backend chosen from the environment.
FIDESLIB_INCLUDES = [
    "fideslib.hpp",
    "Serialize.hpp",
    "Interop.hpp",
    "BackendEnv.hpp",
]


# Functions whose return value is always a ciphertext


# Functions that need cc as first argument (FHE shared functions)
FHE_SHARED_FNS = {
    "mat_vec_mult", "mat_vec_mult_single", "compact_and_extract",
    "extract_payload", "total_sums",
    "dispatch", "large_add_mul",
    "kitnet_ckks", "autoencoder_forward", "anomaly_detector_forward",
}


def stage_binary_name(fn: ast.FnDecl, root_module: str) -> str | None:
    """The binary name of a @stage function, None for a function that is not
    one: the @stage name, else the function's, prefixed with its module's
    when an imported module declares it."""
    name = None
    for ann in fn.annotations:
        if ann.name == "stage":
            name = ann.args.get("name", fn.name)
    if name is None:
        return None
    name = name if isinstance(name, str) else fn.name
    if fn.module and fn.module != root_module:
        name = f"{fn.module}_{name}"
    return name


@dataclass
class StageInfo:
    """Metadata about a @stage function for code generation."""
    name: str
    fn: ast.FnDecl
    domain: Domain
    hardware: dict | None = None
    io_specs: list[ast.IoSpec] = field(default_factory=list)


class CodegenError(Exception):
    """A construct the codegen cannot translate correctly (as opposed to a
    semantic error in the .niob source, which analyze() reports)."""


RECIPE_HELPERS = r"""
#include <cmath>
#include <complex>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <deque>
#include <mutex>
#include <stdexcept>
#include <string>
#include <type_traits>
#include <unordered_map>
// nb_recipe: what a data transform's diagonals are made of (dsl_fhe/docs/RUN_METADATA.md).
// bsgs_diagonals notes its arguments against the set it returns, and
// load_matrix notes each matrix it reads by a digest of its values, so that a
// set built from a loaded matrix names the file and the offsets it reads,
// whatever copies the matrix went through on the way. A set built any other
// way, or changed after bsgs_diagonals returned it, has no recipe.
// Off unless NB_DT_RECIPES names a file, to which every product appends one
// JSON line (schema nb.data_transform_recipe: its recipe, the level and slots
// its diagonals are encoded at), or a hook is installed (nb_recipe::hook(),
// called at every diagonal encoded).
namespace nb_recipe {
struct Source { std::string file; uint64_t rows = 0, cols = 0, digest = 0; };
struct Diagonals {
    Source source;                 // file empty: not a loaded matrix
    uint64_t id = 0;               // the set's number in this process
    uint32_t row0 = 0, col0 = 0, width = 0, count = 0, bstep = 0;
    uint32_t region = 0, length = 0, r_lo = 0, r_hi = 0;
    double scale = 1.0;
    const void* outer = nullptr;   // identity of the returned set
    const void* first = nullptr;
    size_t n = 0;
    uint64_t values = 0;           // digest of the set's values when it was returned
};
// r: the set's recipe (nullptr: none); k: the diagonal; plaintext: the
// back end's Plaintext object just encoded from values
using Hook = void (*)(const Diagonals* r, size_t k, uint32_t level, uint32_t slots,
                      const void* plaintext, const std::vector<double>& values);
inline Hook& hook() { static Hook h = nullptr; return h; }
inline FILE* manifest() {
    static FILE* f = [] {
        const char* e = std::getenv("NB_DT_RECIPES");
        if (!e || !*e) e = std::getenv("NB_LT_RECIPES");  // the earlier name, still read
        return e && *e ? std::fopen(e, "a") : nullptr;
    }();
    return f;
}
inline bool on() { return manifest() != nullptr || hook() != nullptr; }
struct Registry {
    std::mutex mu;
    std::unordered_map<uint64_t, Source> sources;
    std::deque<Diagonals> sets;    // a deque: the pointers find() returns stay valid
    uint64_t next_set = 0, next_product = 0;
};
inline Registry& registry() { static Registry& r = *new Registry; return r; }
// The digest of a matrix's values (dsl_fhe/docs/RUN_METADATA.md, "digest").
inline uint64_t digest(const std::vector<std::vector<double>>& m) {
    uint64_t h = 0xcbf29ce484222325ULL ^ m.size();
    for (const auto& row : m) {
        h = (h ^ row.size()) * 0x100000001b3ULL;
        for (double v : row) {
            uint64_t u;
            std::memcpy(&u, &v, sizeof u);
            h = (h ^ u) * 0x100000001b3ULL;
            h ^= h >> 31;
        }
    }
    return h;
}
inline void note_source(const std::filesystem::path& file, size_t cols, const std::vector<std::vector<double>>& m) {
    if (!on()) return;
    Source s{file.string(), m.size(), cols, digest(m)};
    auto& r = registry();
    std::lock_guard<std::mutex> g(r.mu);
    r.sources[s.digest] = s;
}
inline void note(const std::vector<std::vector<double>>& d, const std::vector<std::vector<double>>& w, Diagonals rc) {
    if (!on()) return;
    const uint64_t h = digest(w);
    rc.values = digest(d);
    auto& r = registry();
    std::lock_guard<std::mutex> g(r.mu);
    auto it = r.sources.find(h);
    if (it != r.sources.end() && it->second.rows == w.size()) rc.source = it->second;
    else rc.source = Source{"", w.size(), w.empty() ? 0 : w[0].size(), h};
    rc.id = r.next_set++;
    rc.outer = d.data();
    rc.first = d.empty() ? nullptr : d[0].data();
    rc.n = d.size();
    for (auto& e : r.sets)
        if (e.outer == rc.outer) { e = rc; return; }
    r.sets.push_back(rc);
}
// The recipe of the set d, when d is still the set bsgs_diagonals returned:
// the same storage and the same values (storage alone is not enough: a set
// freed and another allocated in its place has the same addresses).
inline const Diagonals* find(const std::vector<std::vector<double>>& d) {
    if (!on() || d.empty()) return nullptr;
    const Diagonals* hit = nullptr;
    {
        auto& r = registry();
        std::lock_guard<std::mutex> g(r.mu);
        for (auto it = r.sets.rbegin(); it != r.sets.rend(); ++it)
            if (it->outer == d.data() && it->n == d.size() && it->first == d[0].data()) { hit = &*it; break; }
    }
    return hit && hit->values == digest(d) ? hit : nullptr;
}
inline void json_string(FILE* f, const std::string& s) {
    std::fputc('"', f);
    for (char c : s) {
        if (c == '"' || c == '\\') std::fputc('\\', f);
        if (static_cast<unsigned char>(c) < 0x20) { std::fprintf(f, "\\u%04x", c); continue; }
        std::fputc(c, f);
    }
    std::fputc('"', f);
}
// one product: its recipe (or null), its diagonal count, the encoding
inline void emit(const Diagonals* rc, size_t n, uint32_t level, uint32_t slots) {
    FILE* f = manifest();
    if (!f) return;
    if (rc && !std::isfinite(rc->scale)) rc = nullptr;  // not a JSON number: no recipe
    auto& r = registry();
    std::lock_guard<std::mutex> g(r.mu);
    std::fprintf(f, "{\"schema\": \"nb.data_transform_recipe\", \"version\": 1, \"product\": %llu, \"diagonals\": %zu, "
                    "\"level\": %u, \"slots\": %u, \"noise_scale_deg\": 1, \"recipe\": ",
                 static_cast<unsigned long long>(r.next_product++), n, level, slots);
    if (!rc) {
        std::fprintf(f, "null}\n");
    } else {
        std::fprintf(f, "{\"kind\": \"bsgs_diagonals\", \"set\": %llu, \"file\": ", static_cast<unsigned long long>(rc->id));
        if (rc->source.file.empty()) std::fprintf(f, "null"); else json_string(f, rc->source.file);
        std::fprintf(f, ", \"rows\": %llu, \"cols\": %llu, \"digest\": \"%016llx\", \"row0\": %u, \"col0\": %u, \"width\": %u, "
                        "\"count\": %u, \"bstep\": %u, \"region\": %u, \"length\": %u, \"r_lo\": %u, \"r_hi\": %u, \"scale\": %.17g}}\n",
                     static_cast<unsigned long long>(rc->source.rows), static_cast<unsigned long long>(rc->source.cols),
                     static_cast<unsigned long long>(rc->source.digest), rc->row0, rc->col0, rc->width, rc->count, rc->bstep,
                     rc->region, rc->length, rc->r_lo, rc->r_hi, rc->scale);
    }
    std::fflush(f);
}
inline void encoded(const Diagonals* rc, size_t k, uint32_t level, uint32_t slots, const void* pt,
                    const std::vector<double>& values) {
    if (Hook h = hook()) h(rc, k, level, slots, pt, values);
}
// Every other plaintext a ciphertext-vector operation encodes (ct + v, ct - v, ct * v):
// the back end's Plaintext object just encoded from `values`, with noise scale
// degree 1. Numbered in the order they are encoded, from 0: the n-th is the
// plaintext vector "pv:<n>". With NB_PLAINTEXT_VECTORS=<dir>, its values go to
// <dir>/pv_<n>.f64 (raw float64, little-endian, no header) and one JSON line to
// <dir>/vectors.jsonl (schema nb.plaintext_vector), so that a run can encode it
// again exactly as the program did; a hook (nb_recipe::plain_hook()) sees each.
using PlainHook = void (*)(const void* plaintext, const std::vector<double>& values);
inline PlainHook& plain_hook() { static PlainHook h = nullptr; return h; }
inline const char* vectors_dir() {
    static const char* d = [] { const char* e = std::getenv("NB_PLAINTEXT_VECTORS"); return e && *e ? e : nullptr; }();
    return d;
}
struct Vectors {
    std::mutex mu;
    uint64_t next = 0;
    FILE* index = nullptr;
};
inline Vectors& vectors() { static Vectors& v = *new Vectors; return v; }
inline void write_vector(const char* dir, uint32_t level, uint32_t slots, const std::vector<double>& values,
                         bool coefficients = false) {
    static_assert(sizeof(double) == 8, "pv_<n>.f64 holds float64 values");
    auto& v = vectors();
    std::lock_guard<std::mutex> g(v.mu);
    const uint64_t n = v.next++;
    if (!v.index) {
        std::filesystem::create_directories(dir);
        v.index = std::fopen((std::filesystem::path(dir) / "vectors.jsonl").c_str(), "a");
        if (!v.index) throw std::runtime_error(std::string("nb_recipe: cannot append to ") + dir + "/vectors.jsonl");
    }
    const auto file = std::filesystem::path(dir) / ("pv_" + std::to_string(n) + ".f64");
    FILE* f = std::fopen(file.c_str(), "wb");
    if (!f || std::fwrite(values.data(), sizeof(double), values.size(), f) != values.size() || std::fclose(f) != 0)
        throw std::runtime_error("nb_recipe: cannot write " + file.string());
    std::fprintf(v.index, "{\"schema\": \"%s\", \"version\": 1, \"tag\": \"pv:%llu\", \"length\": %zu, "
                          "\"level\": %u, \"slots\": %u, \"noise_scale_deg\": 1}\n",
                 coefficients ? "nb.plaintext_coefficients" : "nb.plaintext_vector",
                 static_cast<unsigned long long>(n), values.size(), level, slots);
    std::fflush(v.index);
}
template <typename P>
inline void plaintext(const P* pt, const std::vector<double>& values) {
    if (const char* dir = vectors_dir())
        write_vector(dir, static_cast<uint32_t>((*pt)->GetLevel()), static_cast<uint32_t>((*pt)->GetSlots()), values);
    if (PlainHook h = plain_hook()) h(pt, values);
}
// The plaintext mul_coeffs encodes: `values` are its polynomial's ring_dim real
// coefficients, not slot values. It is numbered with the plaintext vectors
// ("pv:<n>") and written the same way, under its own schema
// (nb.plaintext_coefficients), so that a run can rebuild it without the
// embedding: the encoded polynomial is round(values[k] * scale) at coefficient k.
template <typename P>
inline void coefficients(const P* pt, const std::vector<double>& values) {
    if (const char* dir = vectors_dir())
        write_vector(dir, static_cast<uint32_t>((*pt)->GetLevel()), static_cast<uint32_t>((*pt)->GetSlots()), values, true);
    if (PlainHook h = plain_hook()) h(pt, values);
}
}  // namespace nb_recipe
// Coefficient-domain plaintexts (encrypt_coeffs, decrypt_coeffs, mul_coeffs).
// A CKKS plaintext of ring dimension N packs N/2 complex slots; slot j is the
// polynomial evaluated at zeta^(5^j), zeta = exp(i * pi / N). to_slots gives the
// slot values of the polynomial with real coefficients c[0 .. N), from_slots the
// coefficients back: with X^(N/2) = i at every such point, the N/2 values
// z[k] = c[k] + i * c[k + N/2] are evaluated by one FFT of size N/2.
namespace nb_coeffs {
inline void fft(std::vector<std::complex<double>>& a, bool inverse) {
    const size_t n = a.size();
    for (size_t i = 1, j = 0; i < n; ++i) {
        size_t bit = n >> 1;
        for (; j & bit; bit >>= 1) j ^= bit;
        j ^= bit;
        if (i < j) std::swap(a[i], a[j]);
    }
    const double pi = std::acos(-1.0);
    for (size_t len = 2; len <= n; len <<= 1) {
        const double ang = 2.0 * pi / static_cast<double>(len) * (inverse ? -1.0 : 1.0);
        std::vector<std::complex<double>> w(len / 2);
        for (size_t k = 0; k < len / 2; ++k) w[k] = std::polar(1.0, ang * static_cast<double>(k));
        for (size_t i = 0; i < n; i += len)
            for (size_t k = 0; k < len / 2; ++k) {
                const auto u = a[i + k], v = a[i + k + len / 2] * w[k];
                a[i + k] = u + v;
                a[i + k + len / 2] = u - v;
            }
    }
    if (inverse)
        for (auto& x : a) x /= static_cast<double>(n);
}
// m[j] = (5^j mod 2N - 1) / 4: slot j is entry m[j] of the size-N/2 transform
inline std::vector<uint32_t> slot_index(uint32_t ring) {
    std::vector<uint32_t> m(ring / 2);
    uint64_t p = 1;
    for (uint32_t j = 0; j < ring / 2; ++j) {
        m[j] = static_cast<uint32_t>((p - 1) / 4);
        p = p * 5 % (2ULL * ring);
    }
    return m;
}
inline void check_ring(uint32_t ring, size_t length, const char* what) {
    if (ring < 4 || (ring & (ring - 1)) != 0 || length != ring)
        throw std::runtime_error(std::string(what) + ": " + std::to_string(length) + " coefficients for a ring of dimension " +
                                 std::to_string(ring) + " (one per coefficient)");
}
inline std::vector<std::complex<double>> to_slots(const std::vector<double>& c, uint32_t ring) {
    check_ring(ring, c.size(), "coefficient plaintext");
    const uint32_t h = ring / 2;
    const double pi = std::acos(-1.0);
    std::vector<std::complex<double>> a(h);
    for (uint32_t k = 0; k < h; ++k) a[k] = std::complex<double>(c[k], c[k + h]) * std::polar(1.0, pi * k / ring);
    fft(a, false);
    const auto m = slot_index(ring);
    std::vector<std::complex<double>> u(h);
    for (uint32_t j = 0; j < h; ++j) u[j] = a[m[j]];
    return u;
}
inline std::vector<double> from_slots(const std::vector<std::complex<double>>& u, uint32_t ring) {
    const uint32_t h = ring / 2;
    if (u.size() < h) throw std::runtime_error("decrypt_coeffs: " + std::to_string(u.size()) + " slots, expected " + std::to_string(h));
    const double pi = std::acos(-1.0);
    const auto m = slot_index(ring);
    std::vector<std::complex<double>> a(h);
    for (uint32_t j = 0; j < h; ++j) a[m[j]] = u[j];
    fft(a, true);
    std::vector<double> c(ring);
    for (uint32_t k = 0; k < h; ++k) {
        const auto z = a[k] * std::polar(1.0, -pi * k / ring);
        c[k] = z.real();
        c[k + h] = z.imag();
    }
    return c;
}
}  // namespace nb_coeffs
// bsgs_diagonals(w, row0, col0, width, count, bstep, region, length, r_lo, r_hi, s):
// the diagonals of the width x width submatrix of w at (row0, col0) that
// linear_transform takes with this bstep. Diagonal k (k < count) is a vector of
// `length` slots; in each region r of r_lo .. r_hi, its slots
// r * region + shift + i (i < width, shift = bstep * (k / bstep), the
// counter-rotation of k's giant step) hold w[row0 + (i + k) % width][col0 + i] * s,
// and every other slot holds 0 * s.
inline std::vector<std::vector<double>> nb_bsgs_diagonals(const std::vector<std::vector<double>>& w, uint32_t row0,
                                                          uint32_t col0, uint32_t width, uint32_t count, uint32_t bstep,
                                                          uint32_t region, uint32_t length, uint32_t r_lo, uint32_t r_hi,
                                                          double s) {
    if (bstep == 0) throw std::runtime_error("bsgs_diagonals: bstep must be positive");
    if (width > 0 && count > 0 && r_lo <= r_hi) {
        if (uint64_t(row0) + width > w.size())
            throw std::runtime_error("bsgs_diagonals: rows row0 .. row0 + width - 1 are not all in the matrix");
        for (uint32_t i = 0; i < width; ++i)
            if (uint64_t(col0) + width > w[row0 + i].size())
                throw std::runtime_error("bsgs_diagonals: columns col0 .. col0 + width - 1 are not all in the matrix");
        if (uint64_t(r_hi) * region + uint64_t(count - 1) / bstep * bstep + width > length)
            throw std::runtime_error("bsgs_diagonals: region r_hi's last slot is past length");
    }
    std::vector<std::vector<double>> d(count);
    for (uint32_t k = 0; k < count; ++k) {
        const uint32_t shift = k / bstep * bstep;
        std::vector<double>& m = d[k];
        m.assign(length, 0.0 * s);
        for (uint64_t r = r_lo; r <= r_hi; ++r)
            for (uint32_t i = 0; i < width; ++i)
                m[r * region + shift + i] = w[row0 + (i + k) % width][col0 + i] * s;
    }
    nb_recipe::Diagonals rc;
    rc.row0 = row0; rc.col0 = col0; rc.width = width; rc.count = count; rc.bstep = bstep;
    rc.region = region; rc.length = length; rc.r_lo = r_lo; rc.r_hi = r_hi; rc.scale = s;
    nb_recipe::note(d, w, rc);
    return d;
}
"""


class CodeGenerator:
    """Generates OpenFHE C++ from a checked nb AST."""

    def __init__(self, program: ast.Program, analyzer: SemanticAnalyzer,
                 backend: str = "openfhe"):
        if backend not in BACKENDS:
            raise CodegenError(
                f"unknown backend {backend!r} (expected one of {', '.join(BACKENDS)})")
        self.program = program
        self.sa = analyzer
        self.backend = backend
        self.indent_level = 0
        self.out: TextIO = io.StringIO()
        self.stages: list[StageInfo] = []
        self.shared_fns: list[ast.FnDecl] = []
        self.consts: list[ast.ConstDecl] = []
        # compile-time overrides (params.ParamOverride) the program was built with
        self.params: list = []
        self.enums: list[ast.EnumDecl] = []
        self.structs: list[ast.StructDecl] = []
        self.wires: list[ast.WireDecl] = []
        self.externs: list[ast.ExternDecl] = []
        self.scheme: ast.SchemeDecl | None = None
        self.requires: list[str] = []
        self.requires_args: dict = {}  # capability -> argument Expr (rotate(...))
        self._current_fn: ast.FnDecl | None = None
        self._in_return_expr: bool = False  # set when generating return expression value
        self._keygen_vars: set[str] = set()  # variables assigned from keygen()
        self._local_var_cpp_types: dict[str, str] = {}  # track local variable C++ types
        self._declared_vars: set[str] = set()  # track declared variable names for let-rebinding
        # Structurally-known encrypted/plaintext locals (from annotations,
        # builtin return kinds, and let-binding flow). Consulted by
        # _is_encrypted_expr BEFORE the name heuristic, so a plainly-named
        # ciphertext (or an encrypted-sounding plaintext) is still classified
        # correctly. Cleared per generated function alongside _declared_vars.
        self._enc_vars: set[str] = set()
        self._plain_vars: set[str] = set()
        # Locals holding a loaded wire struct: name -> wire type name, so
        # field accesses (w.field) resolve from the wire declaration.
        self._wire_vars: dict[str, str] = {}
        # Plaintext-reference mode: when True, expression/type/IO generation
        # produces the cleartext twin (enc<T> -> std::vector<double> slot
        # vectors, FHE ops -> nb_plain:: elementwise helpers, wire IO ->
        # {field}.ref.bin raw-double files). Set only while emitting
        # <stage>_ref.cpp translation units.
        self._plain_mode: bool = False
        self._current_stage_hardware: bool = False
        self._current_stage_domain: Domain | None = None
        # save() sites inside the current @hardware stage body. A cache-valid
        # run executes zero FHE ops (the stage function is never called), so
        # every save()d ciphertext must be probe()d during recording and
        # reconstructed by main()'s replay branch via result(). Entries:
        # {"name": probe name, "path": C++ path expr, "field": optional
        #  "{field}.bin" suffix for multi-field dir saves, "loops": the
        #  enclosing range loops (outermost first) of a save() made in a loop}.
        self._hw_stage_saves: list[dict] = []
        # The for-loops around the statement being generated, outermost first:
        # {"var", "start", "end", "op", "start_ast", "end_ast"} for a loop over
        # a range, {"vars": [...], "range": False} for any other loop. A save()
        # in an @hardware stage reads it to probe once per iteration.
        self._loop_frames: list[dict] = []
        # The module the program being compiled declares ("" = none: the
        # global namespace). Imported modules' declarations are emitted in
        # `namespace <module>` and their stages prefixed `<module>_`.
        self.root_module: str = program.module_name
        # Modules in emission order: imports (dependencies first) then the
        # root, which is how the loader merged the items.
        self.module_order: list[str] = []
        for item in program.items:
            if item.module not in self.module_order:
                self.module_order.append(item.module)
        if not self.module_order:
            self.module_order = [self.root_module]
        self._classify_items()
        # User-function signatures: canonical name -> FnDecl. Lets
        # encrypted-ness (and vector-ness) of user-fn calls resolve from
        # declared return types instead of hardcoded name sets. Every
        # reference in the AST already carries the canonical name (the
        # module loader rewrote it), so a bare lookup needs no module.
        self._fn_sigs: dict[str, ast.FnDecl] = {
            self._decl_name(f): f for f in self.shared_fns}
        self._fn_sigs.update({self._decl_name(s.fn): s.fn for s in self.stages})

    # ----- Modules -----

    @staticmethod
    def _decl_name(decl) -> str:
        """Canonical (module-qualified) name of a declaration."""
        return fqn(decl.module, decl.name)

    def _wire_by_name(self, name: str):
        """The wire declaration a canonical name refers to, or None."""
        return next((w for w in self.wires if self._decl_name(w) == name), None)

    def _module_fn_names(self, module: str) -> set[str]:
        return {f.name for f in self.shared_fns if f.module == module}

    @staticmethod
    def _instance_module(stage: StageInfo) -> str | None:
        """The module declaring the Instance type a stage takes, when its
        `inst` parameter names one (`simple::Instance` -> "simple")."""
        for p in stage.fn.params:
            if isinstance(p.type_ann, ast.NamedType) and (
                    p.name == "inst" or base_name(p.type_ann.name) == "Instance"):
                return module_of(p.type_ann.name)
        return None

    def _helper_module(self, stage: StageInfo, *names: str) -> tuple[str, set[str]]:
        """The module whose shared functions main() calls for a stage's
        directory helpers: the stage's own module when it declares any of
        `names`, else the module of the stage's Instance type (a module that
        composes another may lean on its layout), else the stage's module."""
        own = stage.fn.module
        own_fns = self._module_fn_names(own)
        if own_fns & set(names):
            return own, own_fns
        inst_mod = self._instance_module(stage)
        if inst_mod is not None and inst_mod != own:
            inst_fns = self._module_fn_names(inst_mod)
            if inst_fns & set(names):
                return inst_mod, inst_fns
        return own, own_fns

    def _open_namespace(self, module: str):
        if module:
            self.wl(f"namespace {module} {{")
            self.blank()

    def _close_namespace(self, module: str):
        if module:
            self.wl(f"}}  // namespace {module}")
            self.blank()

    def _classify_items(self):
        for item in self.program.items:
            if isinstance(item, ast.FnDecl):
                stage = self._get_stage(item)
                if stage:
                    self.stages.append(stage)
                else:
                    self.shared_fns.append(item)
            elif isinstance(item, ast.ConstDecl):
                self.consts.append(item)
            elif isinstance(item, ast.EnumDecl):
                self.enums.append(item)
            elif isinstance(item, ast.StructDecl):
                self.structs.append(item)
            elif isinstance(item, ast.WireDecl):
                self.wires.append(item)
            elif isinstance(item, ast.ExternDecl):
                self.externs.append(item)
            elif isinstance(item, ast.SchemeDecl):
                self.scheme = item
            elif isinstance(item, ast.RequiresDecl):
                self.requires = item.capabilities
                self.requires_args = dict(getattr(item, "args", {}) or {})
                # Only rotate(<expr>) reads its argument; reject the others
                # instead of silently ignoring them.
                unused = sorted(set(self.requires_args) - {"rotate"})
                if unused:
                    raise CodegenError(
                        f"capability {unused[0]!r} takes no argument in the "
                        "requires declaration (only rotate(<indices>) does)")
        # The bootstrap budget is static: keygen sizes the keys with it and
        # every server stage re-runs EvalBootstrapSetup with it, so a
        # per-stage override would make the two diverge silently.
        # The same for the iterations (keygen reserves their level) and the
        # precision (a call overrides it with precision: P instead).
        # The linear-transform mode and memory shape nb_shared.h, which every
        # stage shares.
        for fn in self.shared_fns + [s.fn for s in self.stages]:
            for ov in self._scheme_overrides(fn):
                for key in ("bootstrap_budget", "bootstrap_iterations",
                            "bootstrap_precision", "linear_transform",
                            "linear_transform_memory", "linear_transform_batch",
                            "linear_transform_encode"):
                    if key in ov:
                        raise CodegenError(
                            f"scheme.override({key}: ...) in {fn.name!r}: "
                            f"the {key.replace('_', ' ')} cannot be overridden "
                            "per stage (set it once in the scheme block)")
        if self._fideslib:
            # The haze engine records the FHETCH trace of a server stage by
            # itself (and the cuda/cpu engines have no trace), so the
            # Niobium record/replay instrumentation of @hardware stages is
            # not generated: the stage is an ordinary server stage.
            for stage in self.stages:
                stage.hardware = None
            for cap in ("replicate", "running_sums"):
                if cap in self.requires:
                    self._fideslib_unsupported(
                        f"the `{cap}` capability (its support library calls "
                        "OpenFHE directly)")
            if self.externs:
                self._fideslib_unsupported(
                    "extern declarations (external OpenFHE C++ sources)")

    @property
    def _fideslib(self) -> bool:
        return self.backend == "fideslib"

    def _fideslib_unsupported(self, what: str):
        raise CodegenError(
            f"the fideslib backend does not support {what} yet; "
            "compile without --backend fideslib, or rewrite the program "
            "without it")

    def _get_stage(self, fn: ast.FnDecl) -> StageInfo | None:
        # An imported module's stage keeps its own binary, named after the
        # module so two modules' `compute` stages cannot collide.
        stage_name = stage_binary_name(fn, self.root_module)
        domain = Domain.SHARED
        hardware = None
        for ann in fn.annotations:
            if ann.name == "client":
                domain = Domain.CLIENT
            if ann.name == "server":
                domain = Domain.SERVER
            if ann.name == "hardware":
                hardware = ann.args
        if stage_name is None:
            return None
        return StageInfo(
            name=stage_name,
            fn=fn,
            domain=domain,
            hardware=hardware,
            io_specs=fn.io_specs,
        )

    # ===== Output helpers =====

    def w(self, text: str = ""):
        self.out.write(text)

    def wl(self, text: str = ""):
        self.out.write("  " * self.indent_level + text + "\n")

    def blank(self):
        self.out.write("\n")

    def indent(self):
        self.indent_level += 1

    def dedent(self):
        self.indent_level -= 1

    # ===== Determine if a function uses FHE operations =====

    def _is_extern_wrapper(self, fn: ast.FnDecl) -> bool:
        """Check if a function body is a single extern_call — these delegate to external C++."""
        stmts = fn.body.stmts if isinstance(fn.body, ast.Block) else (fn.body or [])
        if len(stmts) != 1:
            return False
        stmt = stmts[0]
        # Either a bare extern_call expression or return extern_call(...)
        expr = None
        if isinstance(stmt, ast.ExprStmt) and stmt.expr:
            expr = stmt.expr
        elif isinstance(stmt, ast.ReturnStmt) and stmt.value:
            expr = stmt.value
        if expr and isinstance(expr, ast.CallExpr):
            if isinstance(expr.func, ast.Ident) and expr.func.name == "extern_call":
                return True
        return False

    def _get_extern_call_name(self, fn: ast.FnDecl) -> str | None:
        """Get the external function name from an extern wrapper function."""
        if not self._is_extern_wrapper(fn):
            return None
        stmts = fn.body.stmts if isinstance(fn.body, ast.Block) else (fn.body or [])
        stmt = stmts[0]
        expr = stmt.expr if isinstance(stmt, ast.ExprStmt) else stmt.value
        if expr and isinstance(expr, ast.CallExpr) and expr.args:
            arg0 = expr.args[0].value
            if isinstance(arg0, ast.StringLiteral):
                return arg0.value
        return None

    def _type_has_enc(self, t, seen: frozenset = frozenset()) -> bool:
        """True if a type carries a ciphertext anywhere: enc<...> itself, a
        vec, mat or tuple of them, or a struct or wire with such a field."""
        if t is None:
            return False
        if isinstance(t, ast.EncType):
            return True
        if isinstance(t, (ast.VecType, ast.MatType)):
            return self._type_has_enc(t.elem, seen)
        if isinstance(t, ast.TupleType):
            return any(self._type_has_enc(e, seen) for e in t.elements)
        if isinstance(t, ast.NamedType) and t.name not in seen:
            decl = next((d for d in self.structs + self.wires
                         if t.name in (d.name, self._decl_name(d))), None)
            if decl is not None:
                return any(self._type_has_enc(f.type_ann, seen | {t.name})
                           for f in decl.fields)
        return False

    def _fn_signature_uses_fhe(self, fn: ast.FnDecl) -> bool:
        """A ciphertext in a parameter or the return type, or a library
        function that takes the crypto context."""
        if self._type_has_enc(fn.return_type):
            return True
        if any(self._type_has_enc(p.type_ann) for p in fn.params):
            return True
        return fn.name in FHE_SHARED_FNS

    def _fn_uses_fhe(self, fn: ast.FnDecl) -> bool:
        """Does this function take the crypto context `cc`? Yes if its
        signature carries a ciphertext (`_fn_signature_uses_fhe`), and also
        if it calls, directly or not, a function that takes `cc`, an extern
        wrapper or extern_call: the call sites in its body pass `cc`, so it
        must have one in scope whatever its own parameters are."""
        cache = self.__dict__.setdefault("_uses_fhe_cache", {})
        if id(fn) in cache:
            return cache[id(fn)]
        uses = self._fn_signature_uses_fhe(fn)
        if not uses and fn.body:
            called: dict = {}
            self._collect_called_fns(fn, called)
            uses = any(self._fn_signature_uses_fhe(g) or self._is_extern_wrapper(g)
                       for g in called.values() if g is not fn)
            if not uses:
                uses = any(isinstance(n, ast.CallExpr) and isinstance(n.func, ast.Ident)
                           and (n.func.name == "extern_call"
                                or base_name(n.func.name) in FHE_SHARED_FNS)
                           for n in self._walk_ast(fn.body))
        cache[id(fn)] = uses
        return uses

    # ===== Generate all outputs =====

    def generate_all(self) -> dict[str, str]:
        """Generate all output files. Returns {filename: content}."""
        files = {}
        if self._fideslib:
            for fn in self.shared_fns:
                if self._get_extern_call_name(fn):
                    self._fideslib_unsupported(
                        f"extern_call (in {fn.name!r}: external OpenFHE C++ sources)")
            files["nb_fideslib.h"] = self._gen_fideslib_glue()
        files["nb_shared.h"] = self._gen_shared_header()
        self.ref_stage_names = []
        for stage in self.stages:
            fname = f"{stage.name}.cpp"
            files[fname] = self._gen_stage_file(stage)
            ok, why = self._stage_ref_supported(stage)
            if ok:
                files[f"{stage.name}_ref.cpp"] = self._gen_stage_file_ref(stage)
                self.ref_stage_names.append(f"{stage.name}_ref")
        if self.shared_fns:
            files["nb_shared.cpp"] = self._gen_shared_impl()
        files["CMakeLists.txt"] = self._gen_cmake()
        if self.params:
            files["nb_params.json"] = json.dumps(
                {p.name: p.value for p in self.params}, indent=2) + "\n"
        return files

    def _gen_cmake(self) -> str:
        """Generate CMakeLists.txt for the compiled stages."""
        if self._fideslib:
            return self._gen_cmake_fideslib()
        # Determine extra shared sources from requires capabilities
        extra_src = []
        if "replicate" in self.requires:
            extra_src.append("slot_replication.cpp")
        if "running_sums" in self.requires:
            extra_src.append("running_sums.cpp")

        stage_names = [s.name for s in self.stages] + list(
            getattr(self, "ref_stage_names", []))
        shared_src = " ".join(["nb_shared.cpp"] + extra_src)
        stages_list = "\n  ".join(stage_names)

        # @hardware server stages link the auto-facade lib whole-archive so its
        # strong deserialize-hook symbols override libnbfhetch's weak stubs and
        # cooperative auto-tagging activates. Whole-archive is required because
        # nothing in the generated .cpp references those symbols by name.
        hw_stage_names = [s.name for s in self.stages
                          if s.domain == Domain.SERVER and s.hardware]
        autofacade_link_lines = []
        for stage_name in hw_stage_names:
            autofacade_link_lines.append(
                f'target_link_libraries({stage_name} PRIVATE ${{NB_AUTOFACADE_LIB}} ${{NB_YAMLCPP_LIB}})')
            autofacade_link_lines.append("if(UNIX AND NOT APPLE)")
            autofacade_link_lines.append(
                f'  target_link_options({stage_name} PRIVATE '
                f'"LINKER:--whole-archive,${{NB_AUTOFACADE_LIB}},--no-whole-archive")')
            autofacade_link_lines.append("elseif(APPLE)")
            autofacade_link_lines.append(
                f'  target_link_options({stage_name} PRIVATE '
                f'"LINKER:-force_load,${{NB_AUTOFACADE_LIB}}")')
            autofacade_link_lines.append("endif()")
        autofacade_link_block = "\n".join(autofacade_link_lines)

        # Collect extern source libraries and include directories
        extern_cmake_lines = []
        extern_lib_names = []
        # Add include paths for external sources (SUBMISSION_DIR headers + LOCAL_SRC_DIR bridge headers)
        extern_cmake_lines.append('if(DEFINED SUBMISSION_DIR)')
        extern_cmake_lines.append('  include_directories(${SUBMISSION_DIR}/include)')
        extern_cmake_lines.append('endif()')
        extern_cmake_lines.append('if(DEFINED LOCAL_SRC_DIR)')
        extern_cmake_lines.append('  include_directories(${LOCAL_SRC_DIR})')
        extern_cmake_lines.append('endif()')
        if self.externs:
            extern_cmake_lines.append(
                '# External source libraries (from extern declarations)')
            for ext in self.externs:
                extern_cmake_lines.append(
                    f'if(EXISTS "${{SUBMISSION_DIR}}/src/{ext.source}.cpp")')
                extern_cmake_lines.append(
                    f'  add_library({ext.source} ${{SUBMISSION_DIR}}/src/{ext.source}.cpp)')
                extern_cmake_lines.append(f'endif()')
                extern_lib_names.append(ext.source)
        # Detect extern_call targets: find wrapper functions and add their sources.
        # Checks SUBMISSION_DIR/src first, then LOCAL_SRC_DIR (for local bridges/wrappers).
        # e.g. mlp -> mlp_openfhe.cpp, mlp_function_split_0.cpp, mlp_encryption_utils.cpp,
        #            mlp_common.cpp (shared utils), mlp_bridge.cpp (local DSL wrapper)
        for fn in self.shared_fns:
            ext_name = self._get_extern_call_name(fn)
            if ext_name and ext_name not in [e.source for e in self.externs]:
                for suffix in ["_openfhe", "_function_split_0", "_encryption_utils",
                               "_common", "_bridge"]:
                    lib_name = f"{ext_name}{suffix}"
                    extern_cmake_lines.append(
                        f'if(EXISTS "${{SUBMISSION_DIR}}/src/{lib_name}.cpp")')
                    extern_cmake_lines.append(
                        f'  add_library({lib_name} ${{SUBMISSION_DIR}}/src/{lib_name}.cpp)')
                    extern_cmake_lines.append(
                        f'elseif(DEFINED LOCAL_SRC_DIR AND EXISTS "${{LOCAL_SRC_DIR}}/{lib_name}.cpp")')
                    extern_cmake_lines.append(
                        f'  add_library({lib_name} ${{LOCAL_SRC_DIR}}/{lib_name}.cpp)')
                    extern_cmake_lines.append(f'endif()')
                    extern_lib_names.append(lib_name)

        extern_block = "\n".join(extern_cmake_lines)
        # Link extern libraries to server stages
        # List libraries twice to handle cross-references between static libs
        extern_link_block = ""
        if extern_lib_names:
            server_stages = [s.name for s in self.stages
                             if s.domain == Domain.SERVER]
            for stage_name in server_stages:
                for lib in extern_lib_names:
                    extern_link_block += (
                        f'\nif(TARGET {lib})\n'
                        f'  target_link_libraries({stage_name} PRIVATE {lib})\n'
                        f'endif()')
                # Repeat to resolve cross-references between static libs
                for lib in extern_lib_names:
                    extern_link_block += (
                        f'\nif(TARGET {lib})\n'
                        f'  target_link_libraries({stage_name} PRIVATE {lib})\n'
                        f'endif()')

        return f"""\
# Auto-generated by nbc — do not edit
cmake_minimum_required(VERSION 3.14)
project(nb_generated LANGUAGES CXX)
set(CMAKE_CXX_STANDARD 17)

# The instrumented OpenFHE serialization headers (ciphertext-ser.h,
# cryptocontext-ser.h) fire the niobium_auto deserialize hooks only when
# OPENFHE_CPROBES is defined. libnbfhetch exports this as a PUBLIC compile
# definition, but since we link it by path (not as a CMake target) we must
# define it here so cooperative auto-tagging activates.
add_compile_definitions(OPENFHE_CPROBES)

# Locate the niobium-client repo root. It holds the vendored, Niobium-
# instrumented OpenFHE (vendor/lib/openfhe) and the FHETCH client library
# (vendor/niobium-fhetch, built into libnbfhetch). Walk up from the source dir.
if(NOT DEFINED NIOBIUM_CLIENT_ROOT)
  set(_search_dir "${{CMAKE_CURRENT_SOURCE_DIR}}")
  foreach(_i RANGE 12)
    if(EXISTS "${{_search_dir}}/vendor/niobium-fhetch/include/niobium/compiler.h")
      set(NIOBIUM_CLIENT_ROOT "${{_search_dir}}" CACHE PATH "Path to niobium-client repo root")
      break()
    endif()
    get_filename_component(_search_dir "${{_search_dir}}/.." ABSOLUTE)
  endforeach()
  if(NOT DEFINED NIOBIUM_CLIENT_ROOT)
    message(FATAL_ERROR "Cannot find niobium-client root. Set -DNIOBIUM_CLIENT_ROOT=...")
  endif()
endif()

# A parent build that vendors this client (niobium-compiler) supplies its own
# OpenFHE install and niobium-fhetch checkout in place of the client's vendored
# copies, through the two knobs the client's own CMake takes. Left unset, both
# resolve under NIOBIUM_CLIENT_ROOT.
if(NOT OPENFHE_INSTALL_DIR)
  set(OPENFHE_INSTALL_DIR "${{NIOBIUM_CLIENT_ROOT}}/vendor/lib/openfhe")
endif()
if(NOT NIOBIUM_CLIENT_FHETCH_DIR)
  set(NIOBIUM_CLIENT_FHETCH_DIR "${{NIOBIUM_CLIENT_ROOT}}/vendor/niobium-fhetch")
endif()

set(OPENFHE_LIBRARY_PATH "${{OPENFHE_INSTALL_DIR}}/lib")
set(OPENFHE_INCLUDE_PATH "${{OPENFHE_INSTALL_DIR}}/include/openfhe")
set(OPENFHE_LIBRARIES OPENFHEpke OPENFHEcore OPENFHEbinfhe)

# The recorder and the auto-facade leave this client for niobium-openfhe-stack
# (Fog V2). NIOBIUM_OPENFHE_STACK_DIR names that install: when set, its headers
# and its libraries are searched before the client's trees. Left unset, nothing
# changes.
set(NB_STACK_LIB_DIRS "")
if(NIOBIUM_OPENFHE_STACK_DIR)
  set(NB_STACK_LIB_DIRS
    "${{NIOBIUM_OPENFHE_STACK_DIR}}/lib"
    "${{NIOBIUM_OPENFHE_STACK_DIR}}/lib64")
endif()

# FHETCH client library headers (niobium/compiler.h, fhetch_api.h, ...).
set(FHETCH_INCLUDE_PATH "${{NIOBIUM_CLIENT_FHETCH_DIR}}/include")

include_directories(${{CMAKE_CURRENT_SOURCE_DIR}})
include_directories(${{OPENFHE_INCLUDE_PATH}})
include_directories(${{OPENFHE_INCLUDE_PATH}}/core)
include_directories(${{OPENFHE_INCLUDE_PATH}}/pke)
include_directories(${{OPENFHE_INCLUDE_PATH}}/binfhe)
include_directories(${{OPENFHE_INCLUDE_PATH}}/third-party/include)
if(NIOBIUM_OPENFHE_STACK_DIR)
  include_directories("${{NIOBIUM_OPENFHE_STACK_DIR}}/include")
endif()
include_directories(${{FHETCH_INCLUDE_PATH}})

# Find the prebuilt libnbfhetch (built by the client's `make build`). The
# niobium-openfhe-stack install (if given), the top-level build tree (as a
# subdirectory or as an injected FetchContent dep) and niobium-fhetch's own
# build tree are searched, in that order.
set(FHETCH_LIB_DIRS
  ${{NB_STACK_LIB_DIRS}}
  "${{NIOBIUM_CLIENT_ROOT}}/build/vendor/niobium-fhetch"
  "${{NIOBIUM_CLIENT_ROOT}}/build/_deps/niobium-fhetch-build"
  "${{NIOBIUM_CLIENT_FHETCH_DIR}}/build")
find_library(NBFHETCH_LIB
  NAMES nbfhetch
  PATHS ${{FHETCH_LIB_DIRS}}
  NO_DEFAULT_PATH)
if(NOT NBFHETCH_LIB)
  message(FATAL_ERROR
    "Cannot find libnbfhetch. Build the client first (e.g. `make build` at the "
    "niobium-client root), or set -DNIOBIUM_CLIENT_ROOT=... or "
    "-DNIOBIUM_OPENFHE_STACK_DIR=...")
endif()

# Find libniobium_client_autofacade — provides the strong deserialize-hook
# implementations that drive cooperative auto-tagging on @hardware server
# stages (built when NIOBIUM_CLIENT_WITH_AUTO_FACADE=ON, the default).
find_library(NB_AUTOFACADE_LIB
  NAMES niobium_client_autofacade
  PATHS ${{NB_STACK_LIB_DIRS}} "${{NIOBIUM_CLIENT_ROOT}}/build/src/auto_facade"
  NO_DEFAULT_PATH)
if(NOT NB_AUTOFACADE_LIB)
  message(FATAL_ERROR
    "Cannot find libniobium_client_autofacade. Rebuild the client with "
    "-DNIOBIUM_CLIENT_WITH_AUTO_FACADE=ON, or set -DNIOBIUM_CLIENT_ROOT=... or "
    "-DNIOBIUM_OPENFHE_STACK_DIR=...")
endif()

# The auto-facade reads its (optional) YAML config via yaml-cpp. Prefer a
# system install; otherwise use the copy FetchContent built under the client.
find_library(NB_YAMLCPP_LIB
  NAMES yaml-cpp
  PATHS ${{NB_STACK_LIB_DIRS}} "${{NIOBIUM_CLIENT_ROOT}}/build/_deps/yaml_cpp-build")
if(NOT NB_YAMLCPP_LIB)
  message(FATAL_ERROR "Cannot find yaml-cpp (needed by libniobium_client_autofacade).")
endif()

link_directories(${{OPENFHE_LIBRARY_PATH}})
link_libraries(${{OPENFHE_LIBRARIES}} ${{NBFHETCH_LIB}})

if(NOT APPLE)
  add_link_options(-Wl,--no-as-needed)
endif()

set(_NB_RPATH "${{OPENFHE_LIBRARY_PATH}};${{FHETCH_LIB_DIRS}};${{NIOBIUM_CLIENT_ROOT}}/build/_deps/yaml_cpp-build")
set(CMAKE_BUILD_RPATH "${{_NB_RPATH}}")
set(CMAKE_INSTALL_RPATH "${{_NB_RPATH}}")

{extern_block}

set(SHARED_SRC {shared_src})

set(STAGES
  {stages_list}
)

foreach(stage ${{STAGES}})
  add_executable(${{stage}} ${{stage}}.cpp ${{SHARED_SRC}})
endforeach()
{extern_link_block}

# Cooperative auto-tagging for @hardware server stages.
{autofacade_link_block}
"""

    # ===== FIDESlib backend: the glue header and the CMake template =====

    def _gen_fideslib_glue(self) -> str:
        """nb_fideslib.h: what the generated code needs from the facade that
        its OpenFHE-shaped surface does not carry by itself.

        - the process's one context (the facade's keys carry no context
          pointer, so encrypt/decrypt and the ciphertext loads reach it here);
        - the server's import of the context the client serialized, re-engined
          for the backend FIDESLIB_BACKEND names (cpu, cuda, haze);
        - ciphertext file I/O in OpenFHE's BINARY format: the facade has no
          ciphertext serializer, so the overloads below export and import the
          lbcrypto object. Writes are queued and flushed at the end of main():
          the haze engine reads every marked output back in a single flush,
          after which nothing may be computed, so a save() in the middle of a
          stage must not read back on the spot."""
        return """\
// Auto-generated by nbc — the FIDESlib backend's glue
// DO NOT EDIT — changes will be overwritten
#ifndef NB_FIDESLIB_H_
#define NB_FIDESLIB_H_

#include <any>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

namespace nb_fideslib {

using Context = fideslib::CryptoContext<fideslib::DCRTPoly>;
using Cipher = fideslib::Ciphertext<fideslib::DCRTPoly>;

inline Context& context_slot() {
    static Context cc;
    return cc;
}

// The context every encrypt/decrypt and ciphertext load goes through: set by
// keygen, by the key load of a client stage and by main() of a server stage.
inline void set_context(const Context& cc) { context_slot() = cc; }

inline Context context() {
    auto& cc = context_slot();
    if (!cc) {
        throw std::runtime_error(
            "nb_fideslib: no context is set (keygen or the key load comes first)");
    }
    return cc;
}

// The context a client serialized (cc.bin and its .dev sidecar: rotation
// indices, bootstrap slots, key distribution), re-engined for the backend
// FIDESLIB_BACKEND names. The sidecar's own engine is the client's (cpu).
inline Context import_context(const Context& stored) {
    const auto& host = std::any_cast<const lbcrypto::CryptoContext<lbcrypto::DCRTPoly>&>(stored->host);
    auto cc = fideslib::ImportCryptoContext(host, fideslib::BackendFromEnv(),
                                            stored->multiplicative_depth,
                                            fideslib::LinkedOpenFheReducedNoise());
    cc->rotation_indexes = stored->rotation_indexes;
    cc->slots_bootstrap = stored->slots_bootstrap;
    cc->keyDist = stored->keyDist;
    return cc;
}

struct PendingOutput {
    std::string path;
    Cipher ct;                                       // haze: read back at the flush
    lbcrypto::Ciphertext<lbcrypto::DCRTPoly> host;   // cpu, cuda: read back when queued
};

inline std::vector<PendingOutput>& pending_outputs() {
    static std::vector<PendingOutput> v;
    return v;
}

// A ciphertext write: marked as an output now, written at flush_outputs().
// On the cpu and cuda engines the value is final when it is queued, so it is
// read back to the host here and only the host copy is kept: the device copy
// goes when the stage's own reference does, and a stage that saves many
// ciphertexts as it goes does not hold every one on the device until it
// ends. The haze engine reads its outputs back in
// one flush at the end, so there the ciphertext itself is kept.
inline void queue_output(const std::string& path, const Cipher& ct) {
    if (!ct) {
        throw std::runtime_error("nb_fideslib: writing a null ciphertext to " + path);
    }
    Cipher c = ct;
#ifdef FIDESLIB_HAS_INPUT_TAGS
    // the file names the value as a program output: a recording back end writes
    // the name next to the output when it is marked, so that a runtime can hand
    // the value to the program that reads the file. c shares the caller's
    // ciphertext, which may also be a program input (read from a file and
    // saved unchanged) or be saved to more than one file: its own tag is put
    // back once the output is marked.
    const std::string own_tag = c->tag;
    c->tag = path;
#endif
    context()->MarkOutput(c);
#ifdef FIDESLIB_HAS_INPUT_TAGS
    c->tag = own_tag;
#endif
    if (fideslib::BackendFromEnv() == fideslib::Backend::HAZE) {
        pending_outputs().push_back({path, c, nullptr});
        return;
    }
    context()->RecoverHostCiphertext(c);
    pending_outputs().push_back({path, nullptr, fideslib::ExportCiphertext(c)});
}

// Called at the end of main(), once every output is known. Nothing is
// written if the stage throws before that point: a partial output set would
// pass for a complete one downstream, and the haze engine could not resume
// a program after a readback anyway. It also drops this header's reference
// to the context: the engine must be torn down while main() still runs, not
// from a static's destructor at exit, when libhaze's own statics are gone.
inline void flush_outputs() {
    auto& cc = context_slot();
    for (auto& p : pending_outputs()) {
        if (!p.host) {
            if (cc) {
                cc->RecoverHostCiphertext(p.ct);
            }
            p.host = fideslib::ExportCiphertext(p.ct);
        }
        if (!lbcrypto::Serial::SerializeToFile(p.path, p.host, lbcrypto::SerType::BINARY)) {
            throw std::runtime_error("nb_fideslib: failed to write " + p.path);
        }
    }
    pending_outputs().clear();
    cc.reset();
}

}  // namespace nb_fideslib

// The ciphertext overloads of the facade's file serialization, in OpenFHE's
// BINARY format (the facade serializes contexts and keys only), plus the
// plain wire fields, which go through lbcrypto's cereal serialization.
namespace fideslib::Serial {

inline bool SerializeToFile(const std::string& filename, const nb_fideslib::Cipher& ct,
                            const SerType&) {
    nb_fideslib::queue_output(filename, ct);
    return true;
}

inline bool DeserializeFromFile(const std::string& filename, nb_fideslib::Cipher& ct,
                                const SerType& sertype) {
    lbcrypto::Ciphertext<lbcrypto::DCRTPoly> host;
    bool ok = sertype == BINARY
        ? lbcrypto::Serial::DeserializeFromFile(filename, host, lbcrypto::SerType::BINARY)
        : lbcrypto::Serial::DeserializeFromFile(filename, host, lbcrypto::SerType::JSON);
    if (!ok) {
        return false;
    }
    ct = fideslib::ImportCiphertext(nb_fideslib::context(), host);
#ifdef FIDESLIB_HAS_INPUT_TAGS
    // the file names the value as a program input: a recording back end
    // writes the name next to the input, so that a runtime can bind it again
    ct->tag = filename;
#endif
    return true;
}

template <typename T>
bool SerializeToFile(const std::string& filename, const T& obj, const SerType& sertype) {
    return sertype == BINARY
        ? lbcrypto::Serial::SerializeToFile(filename, obj, lbcrypto::SerType::BINARY)
        : lbcrypto::Serial::SerializeToFile(filename, obj, lbcrypto::SerType::JSON);
}

template <typename T>
bool DeserializeFromFile(const std::string& filename, T& obj, const SerType& sertype) {
    return sertype == BINARY
        ? lbcrypto::Serial::DeserializeFromFile(filename, obj, lbcrypto::SerType::BINARY)
        : lbcrypto::Serial::DeserializeFromFile(filename, obj, lbcrypto::SerType::JSON);
}

}  // namespace fideslib::Serial

#endif  // NB_FIDESLIB_H_
"""

    def _gen_cmake_fideslib(self) -> str:
        """CMakeLists.txt for the fideslib backend: the stages link the
        FIDESlib package and the OpenFHE it was built against; no
        libnbfhetch, no auto-facade, no OPENFHE_CPROBES."""
        stage_names = [s.name for s in self.stages] + list(
            getattr(self, "ref_stage_names", []))
        stages_list = "\n  ".join(stage_names)
        return f"""\
# Auto-generated by nbc — do not edit
cmake_minimum_required(VERSION 3.23)
project(nb_generated LANGUAGES CXX)
# The facade's headers are C++20.
set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

# The FIDESlib install (its CMake package under lib64/cmake/fideslib or
# lib/cmake/fideslib). The OpenFHE the stages see is the patched one FIDESlib
# was built against, never the client's instrumented one, and it comes in
# one of two ways:
#  - a development install (static fideslib.a next to a separate OpenFHE
#    install): pass -DOPENFHE_INSTALL_DIR=<that install> and its shared
#    libraries are linked;
#  - the fork's release package (shared libfideslib.so with OpenFHE absorbed
#    and exported, headers under include/openfhe): leave OPENFHE_INSTALL_DIR
#    unset. Linking a second OpenFHE next to the package's puts two copies of
#    its global state in the process and crashes at the first key operation.
if(NOT FIDESLIB_INSTALL_DIR)
  message(FATAL_ERROR "Set -DFIDESLIB_INSTALL_DIR=<prefix of the FIDESlib install>")
endif()

find_package(fideslib CONFIG REQUIRED
  PATHS "${{FIDESLIB_INSTALL_DIR}}/lib64/cmake/fideslib" "${{FIDESLIB_INSTALL_DIR}}/lib/cmake/fideslib"
  NO_DEFAULT_PATH)

if(OPENFHE_INSTALL_DIR)
  set(OPENFHE_LIBRARY_PATH "${{OPENFHE_INSTALL_DIR}}/lib")
  set(OPENFHE_INCLUDE_PATH "${{OPENFHE_INSTALL_DIR}}/include/openfhe")
  set(OPENFHE_LIBRARIES OPENFHEpke OPENFHEcore OPENFHEbinfhe)
else()
  set(OPENFHE_LIBRARY_PATH "")
  set(OPENFHE_INCLUDE_PATH "${{FIDESLIB_INSTALL_DIR}}/include/openfhe")
  set(OPENFHE_LIBRARIES "")
endif()

include_directories(${{CMAKE_CURRENT_SOURCE_DIR}})
include_directories(${{FIDESLIB_INSTALL_DIR}}/include/fideslib)
include_directories(${{OPENFHE_INCLUDE_PATH}})
include_directories(${{OPENFHE_INCLUDE_PATH}}/core)
include_directories(${{OPENFHE_INCLUDE_PATH}}/pke)
include_directories(${{OPENFHE_INCLUDE_PATH}}/binfhe)
include_directories(${{OPENFHE_INCLUDE_PATH}}/third-party/include)

if(DEFINED SUBMISSION_DIR)
  include_directories(${{SUBMISSION_DIR}}/include)
endif()
if(DEFINED LOCAL_SRC_DIR)
  include_directories(${{LOCAL_SRC_DIR}})
endif()

find_package(OpenMP COMPONENTS CXX)
if(OPENFHE_LIBRARY_PATH)
  link_directories(${{OPENFHE_LIBRARY_PATH}})
endif()
link_libraries(fideslib::fideslib ${{OPENFHE_LIBRARIES}})
if(OpenMP_CXX_FOUND)
  link_libraries(OpenMP::OpenMP_CXX)
endif()

# Where the shared libraries are at run time: OpenFHE's, FIDESlib's (libhaze
# ships beside libfideslib in a package build), and any extra directory the
# build passes (-DNB_EXTRA_RPATH=...; a libhaze built in its own tree).
set(_NB_RPATH "${{OPENFHE_LIBRARY_PATH}};${{FIDESLIB_INSTALL_DIR}}/lib64;${{FIDESLIB_INSTALL_DIR}}/lib")
if(NB_EXTRA_RPATH)
  set(_NB_RPATH "${{_NB_RPATH}};${{NB_EXTRA_RPATH}}")
endif()
set(CMAKE_BUILD_RPATH "${{_NB_RPATH}}")
set(CMAKE_INSTALL_RPATH "${{_NB_RPATH}}")

set(SHARED_SRC nb_shared.cpp)

set(STAGES
  {stages_list}
)

foreach(stage ${{STAGES}})
  add_executable(${{stage}} ${{stage}}.cpp ${{SHARED_SRC}})
endforeach()
"""

    # ===== Shared header =====

    def _gen_shared_header(self) -> str:
        self.out = io.StringIO()
        guard = "NB_SHARED_H_"
        self.wl(f"#ifndef {guard}")
        self.wl(f"#define {guard}")
        self.wl("// Auto-generated by nbc from .niob source files")
        self.wl("// DO NOT EDIT — changes will be overwritten")
        for p in self.params:
            if p.type_name == "scheme":
                self.wl(f"// nbc --scheme {p.name.split('::', 1)[1]}={p.text}")
            else:
                self.wl(f"// nbc --set {p.name}={p.text}")
        self.blank()
        self.wl("#include <vector>")
        self.wl("#include <string>")
        self.wl("#include <filesystem>")
        self.wl("#include <cmath>")
        self.wl("#include <cassert>")
        self.wl("#include <iostream>")
        self.wl("#include <fstream>")
        self.wl("#include <set>")
        self.wl("#include <sstream>")
        self.wl("#include <iomanip>")
        self.wl("#include <algorithm>")
        self.wl("#include <cstdlib>")
        self.wl("#include <functional>")
        self.blank()
        if self._fideslib:
            for inc in FIDESLIB_INCLUDES:
                self.wl(f'#include <{inc}>')
        # The OpenFHE serialization headers: the wire files are OpenFHE's
        # BINARY serialization under both backends.
        for inc in OPENFHE_INCLUDES:
            self.wl(f'#include "{inc}"')
        # Include support libraries based on requires capabilities
        if "replicate" in self.requires:
            self.wl('#include "slot_replication.h"')
        if "running_sums" in self.requires:
            self.wl('#include "running_sums.h"')
        self.blank()
        # External module includes
        for ext in self.externs:
            self.wl(f'#include "{ext.source}.h"')
        # Include headers for extern_call targets
        # e.g. mlp -> mlp_openfhe.h (model declaration), mlp_bridge.h (DSL bridge declaration)
        for fn in self.shared_fns:
            ext_name = self._get_extern_call_name(fn)
            if ext_name:
                self.wl(f'#include "{ext_name}_openfhe.h"')
                self.wl(f'#include "{ext_name}_bridge.h"')
        self.blank()
        if self._fideslib:
            # The facade mirrors the OpenFHE names (CryptoContext, Ciphertext,
            # EvalAdd, ...) in its own namespace; lbcrypto stays qualified.
            self.wl("using namespace fideslib;")
            self.wl("namespace fs = std::filesystem;")
            self.wl('#include "nb_fideslib.h"')
        else:
            self.wl("using namespace lbcrypto;")
            self.wl("namespace fs = std::filesystem;")
        self.blank()

        # Utility template: read2vecs
        self._gen_utility_templates()
        self._gen_linear_transform_helpers()
        self.blank()

        for module in self.module_order:
            self._open_namespace(module)
            self._gen_module_decls(module)
            self._close_namespace(module)

        self.wl(f"#endif  // {guard}")
        return self.out.getvalue()

    def _gen_module_decls(self, module: str):
        """One module's constants, enums, structs, wires, wire twins and
        function prototypes, in that order; emitted inside the module's
        namespace by the caller (bare for the root module)."""
        consts = [c for c in self.consts if c.module == module]
        enums = [e for e in self.enums if e.module == module]
        structs = [s for s in self.structs if s.module == module]
        wires = [w for w in self.wires if w.module == module]
        shared_fns = [f for f in self.shared_fns if f.module == module]

        # Constants
        for c in consts:
            cpp_type = self._type_to_cpp(c.type_ann)
            cpp_val = self._expr_to_cpp(c.value)
            self.wl(f"constexpr {cpp_type} {c.name} = {cpp_val};")
        if consts:
            self.blank()

        # Enums
        for e in enums:
            self.wl(f"enum {e.name} {{")
            self.indent()
            for i, v in enumerate(e.variants):
                comma = "," if i < len(e.variants) - 1 else ""
                self.wl(f"{v} = {i}{comma}")
            self.dedent()
            self.wl("};")
            self.blank()

        # Struct / Wire types as C++ structs
        # Eval key fields in CryptoParams are excluded — they are stored
        # in the CryptoContext and serialized via stream APIs
        SKIP_WIRE_FIELDS = {
            "CryptoParams": {"eval_mult_key", "eval_rot_keys"},
        }
        for s in structs + wires:
            skip_fields = SKIP_WIRE_FIELDS.get(s.name, set())
            self.wl(f"struct {s.name} {{")
            self.indent()
            for f in s.fields:
                if f.name in skip_fields:
                    continue
                cpp_type = self._type_to_cpp(f.type_ann)
                self.wl(f"{cpp_type} {f.name};")
            self.dedent()
            self.wl("};")
            self.blank()

        # Plaintext-reference twins of the wire structs: ciphertext fields
        # become slot vectors (std::vector<double> at each nesting level);
        # key/context fields are dropped (no crypto in the reference).
        KEY_TYPES = {"CryptoContext", "PublicKey", "SecretKey",
                     "EvalMultKey", "EvalAutomorphismKeys"}
        for s in wires:
            self.wl(f"struct {s.name}Ref {{")
            self.indent()
            for f in s.fields:
                if (isinstance(f.type_ann, ast.NamedType)
                        and f.type_ann.name in KEY_TYPES):
                    # Inert placeholder so field accesses (e.g. a bound-but-
                    # unused `let cc = params.context`) still compile.
                    self.wl(f"nb_plain::NoCrypto {f.name};")
                    continue
                saved_mode = self._plain_mode
                self._plain_mode = True
                cpp_type = self._type_to_cpp(f.type_ann)
                self._plain_mode = saved_mode
                self.wl(f"{cpp_type} {f.name};")
            self.dedent()
            self.wl("};")
            self.blank()


        # Forward declarations for shared functions (with default parameter values)
        # Skip extern wrappers — they delegate to external C++ functions
        for fn in shared_fns:
            if self._is_extern_wrapper(fn):
                continue
            self._gen_fn_decl(fn, with_cc=self._fn_uses_fhe(fn),
                              emit_defaults=True)
            self.w(";\n")

        # Forward declare load_kitnet_model if KitNETModel struct exists
        if any(s.name == "KitNETModel" for s in structs):
            self.wl("KitNETModel load_kitnet_model(std::filesystem::path path);")
        self.blank()

    def _gen_linear_transform_helpers(self):
        """nb_linear_transform / nb_linear_transforms (see _gen_linear_transform)."""
        # scheme `linear_transform: chained`: the loop with its rotations
        # chained, the baby steps one rotation by 1 after another and the
        # giant steps summed Horner-style by rotations of bstep. The same
        # number of key switches as the loop, with two rotation keys (1 and
        # bstep) instead of bstep - 1 baby and one per giant step.
        chained = self._lt_mode() == "chained"
        if chained and self._fideslib:
            # How many of a giant step's diagonals are encoded on the device
            # at once: NB_LT_BATCH at run time, else the scheme's
            # linear_transform_batch; 0, or more than bstep, is a whole giant
            # step. Read once.
            self.wl("inline size_t nb_lt_batch(size_t bstep) {")
            self.wl(f"    static const long v = [] {{ const char* e = std::getenv(\"NB_LT_BATCH\"); return e && *e ? std::atol(e) : {self._lt_batch()}L; }}();")
            self.wl("    return v <= 0 || static_cast<size_t>(v) > bstep ? bstep : static_cast<size_t>(v);")
            self.wl("}")
            # Where a chained product's diagonals are encoded: NB_LT_ENCODE
            # (host or device) at run time, else the scheme's
            # linear_transform_encode. Read once.
            self.wl("inline bool nb_lt_on_device() {")
            self.wl(f"    static const bool v = [] {{ const char* e = std::getenv(\"NB_LT_ENCODE\"); return e && *e ? std::string(e) != \"host\" : {'false' if self._lt_encode() == 'host' else 'true'}; }}();")
            self.wl("    return v;")
            self.wl("}")
        self.wl("// linear_transform(ct, d, bstep) = sum_g Rot(sum_b Rot(ct, b) * d[g*bstep + b], g*bstep):")
        self.wl("// the baby-step giant-step diagonal product, d[k] already counter-rotated by")
        self.wl("// its giant step; every diagonal is encoded at the level it is consumed at.")
        self.wl("template <typename CC, typename CT>")
        self.wl("CT nb_linear_transform_from(const CC& cc, const std::vector<CT>& baby,")
        self.wl("                            const std::vector<std::vector<double>>& d, uint32_t bstep) {")
        self.indent()
        self.wl("CT y;")
        # the set's recipe, when they are recorded (nb_recipe)
        self.wl("const nb_recipe::Diagonals* rc = nb_recipe::find(d);")
        self.wl("if (nb_recipe::on() && !baby.empty()) nb_recipe::emit(rc, d.size(), baby[0]->GetLevel(), baby[0]->GetSlots());")
        if chained:
            self.wl("std::vector<CT> parts;")
        self.wl("for (size_t g = 0; g * bstep < d.size(); ++g) {")
        self.indent()
        self.wl("CT part;")
        host_loop = [
            "for (size_t b = 0; b < bstep && g * bstep + b < d.size(); ++b) {",
            "    auto pt = cc->MakeCKKSPackedPlaintext(d[g * bstep + b], 1, baby[b]->GetLevel(), nullptr, baby[b]->GetSlots());",
            "    nb_recipe::encoded(rc, g * bstep + b, baby[b]->GetLevel(), baby[b]->GetSlots(), &pt, d[g * bstep + b]);",
            "    auto term = cc->EvalMult(baby[b], pt);",
            "    part = part ? cc->EvalAdd(part, term) : term;",
            "}",
        ]
        if chained and self._fideslib:
            # chained on fideslib: where the diagonals are encoded is a
            # run-time choice (nb_lt_on_device: NB_LT_ENCODE, else the scheme's
            # linear_transform_encode, device by default).
            # - device: a giant step's diagonals encoded on the device in
            #   batches of nb_lt_batch(bstep) at the baby steps' level (they
            #   share it: a rotation keeps the level). The host still runs each
            #   inverse FFT; the engine does the CRT reduction and the NTT for a
            #   batch in one launch, after one upload of N words per diagonal
            #   instead of L x N. One batch is resident at a time: a whole giant
            #   step by default, fewer diagonals with linear_transform_batch or
            #   NB_LT_BATCH. Faster, and the engine keeps its device-encoding
            #   buffers pooled.
            # - host: one diagonal at a time, encoded on the host and uploaded
            #   at full width: slower, the least device memory.
            # Both are bit-identical (MakeCKKSPackedPlaintext); an engine
            # without a batched device encode loops the single call.
            self.wl("if (nb_lt_on_device()) {")
            self.indent()
            self.wl("const size_t n = std::min<size_t>(bstep, d.size() - g * bstep);")
            self.wl("const size_t nb = nb_lt_batch(bstep);")
            self.wl("for (size_t b0 = 0; b0 < n; b0 += nb) {")
            self.indent()
            self.wl("const size_t m = std::min(nb, n - b0);")
            self.wl("std::vector<std::vector<double>> batch(d.begin() + g * bstep + b0, d.begin() + g * bstep + b0 + m);")
            self.wl("auto pts = cc->MakeCKKSPackedPlaintextDeviceMany(batch, 1, baby[0]->GetLevel(), baby[0]->GetSlots());")
            self.wl("for (size_t b = 0; b < m; ++b) nb_recipe::encoded(rc, g * bstep + b0 + b, baby[0]->GetLevel(), baby[0]->GetSlots(), &pts[b], batch[b]);")
            self.wl("for (size_t b = 0; b < m; ++b) {")
            self.indent()
            self.wl("auto term = cc->EvalMult(baby[b0 + b], pts[b]);")
            self.wl("part = part ? cc->EvalAdd(part, term) : term;")
            self.dedent()
            self.wl("}")
            self.dedent()
            self.wl("}")
            self.dedent()
            self.wl("} else {")
            self.indent()
            for line in host_loop:
                self.wl(line)
            self.dedent()
            self.wl("}")
        else:
            for line in host_loop:
                self.wl(line)
        if chained:
            # Horner over the giant steps (run from the last one down):
            # y = Rot(y, bstep) + part_g, one rotation key for every step
            self.wl("parts.push_back(part);")
        else:
            self.wl("if (g > 0) part = cc->EvalRotate(part, static_cast<int32_t>(g * bstep));")
            self.wl("y = y ? cc->EvalAdd(y, part) : part;")
        self.dedent()
        self.wl("}")
        if chained:
            self.wl("for (size_t g = parts.size(); g-- > 0;)")
            self.wl("    y = y ? cc->EvalAdd(cc->EvalRotate(y, static_cast<int32_t>(bstep)), parts[g]) : parts[g];")
        self.wl("return y;")
        self.dedent()
        self.wl("}")
        self.wl("template <typename CC, typename CT>")
        self.wl("std::vector<CT> nb_baby_rotations(const CC& cc, const CT& ct, size_t n) {")
        self.wl("    std::vector<CT> baby(n);")
        if chained:
            # each baby step one rotation by 1 from the previous one
            self.wl("    for (size_t b = 0; b < n; ++b) baby[b] = b == 0 ? ct : cc->EvalRotate(baby[b - 1], 1);")
        else:
            self.wl("    for (size_t b = 0; b < n; ++b) baby[b] = b == 0 ? ct : cc->EvalRotate(ct, static_cast<int32_t>(b));")
        self.wl("    return baby;")
        self.wl("}")
        self.wl("template <typename CC, typename CT>")
        self.wl("CT nb_linear_transform_loop(const CC& cc, const CT& ct, const std::vector<std::vector<double>>& d, uint32_t bstep) {")
        self.wl("    return nb_linear_transform_from(cc, nb_baby_rotations(cc, ct, std::min<size_t>(bstep, d.size())), d, bstep);")
        self.wl("}")
        self.wl("template <typename CC, typename CT>")
        self.wl("std::vector<CT> nb_linear_transforms_loop(const CC& cc, const CT& ct,")
        self.wl("                                          const std::vector<std::vector<std::vector<double>>>& sets, uint32_t bstep) {")
        self.wl("    size_t n = 0;")
        self.wl("    for (auto& d : sets) n = std::max(n, std::min<size_t>(bstep, d.size()));")
        self.wl("    auto baby = nb_baby_rotations(cc, ct, n);  // shared by every set")
        self.wl("    std::vector<CT> r;")
        self.wl("    for (auto& d : sets) r.push_back(nb_linear_transform_from(cc, baby, d, bstep));")
        self.wl("    return r;")
        self.wl("}")
        # scheme `linear_transform: loop` takes the loop on fideslib too: one
        # diagonal encoded and multiplied at a time, the least device memory.
        if not self._fideslib or self._lt_mode() in ("loop", "chained"):
            self.wl("template <typename CC, typename CT>")
            self.wl("CT nb_linear_transform(const CC& cc, const CT& ct, const std::vector<std::vector<double>>& d, uint32_t bstep) {")
            self.wl("    return nb_linear_transform_loop(cc, ct, d, bstep);")
            self.wl("}")
            self.wl("template <typename CC, typename CT>")
            self.wl("std::vector<CT> nb_linear_transforms(const CC& cc, const CT& ct,")
            self.wl("                                     const std::vector<std::vector<std::vector<double>>>& sets, uint32_t bstep) {")
            self.wl("    return nb_linear_transforms_loop(cc, ct, sets, bstep);")
            self.wl("}")
            self.blank()
            return
        # The facade's fused transform: one hoisted rotation and one MAC kernel on
        # the cuda engine, OpenFHE's composition on cpu; haze has none, so the loop.
        # Its contract (CryptoContext.hpp) is the loop's: d[k] counter-rotated by
        # bstep * (k / bstep), every diagonal at the level the products happen at,
        # which is ct's level, or one more when ct arrives un-rescaled.
        self.wl("inline std::vector<Plaintext> nb_lt_encode(const CryptoContext<DCRTPoly>& cc, const Ciphertext<DCRTPoly>& ct,")
        self.wl("                                           const std::vector<std::vector<double>>& d) {")
        self.wl("    const uint32_t level = ct->GetLevel() + (ct->GetNoiseScaleDeg() == 2 ? 1 : 0);")
        # Device encode: the host runs the inverse FFT and the rounding, the
        # engine the CRT reduction and the NTT, one upload of N words per
        # diagonal instead of L x N, the whole set in one copy. Bit-identical
        # to MakeCKKSPackedPlaintext; on an engine without it (cpu) it is that
        # call. The plaintexts are device-only, which a transform diagonal is.
        self.wl("    return cc->MakeCKKSPackedPlaintextDeviceMany(d, 1, level, ct->GetSlots());")
        self.wl("}")
        # Device memory bounds a call: its diagonals are all resident at once
        # (device-encoded ones at twice a loaded plaintext's size), so a product
        # whose diagonals exceed the scheme's linear_transform_memory (6 GB by
        # default) is split
        # into chunks of whole giant steps. The facade's offset parameter makes
        # a chunk the transform over rotations [k0, k0 + n): every diagonal
        # keeps the counter-rotation of its global giant step, which is what
        # the chunk's contract requires with offset k0, and the chunks' results
        # add up to the whole product. A chunk's offset is a giant step, whose
        # rotation key the BSGS circuit already has.
        self.wl("inline size_t nb_lt_chunk(const CryptoContext<DCRTPoly>& cc, const Ciphertext<DCRTPoly>& ct,")
        self.wl("                          size_t sets, size_t n, uint32_t bstep) {")
        # NB_LT_MEMORY_GB overrides the scheme's linear_transform_memory at
        # run time: the chunks are whole giant steps, whose rotation keys the
        # circuit has whatever the budget, so one build serves devices of
        # different memory
        self.wl(f"    static const double budget = [] {{ const char* e = std::getenv(\"NB_LT_MEMORY_GB\"); return e && *e ? std::atof(e) * 1e9 : {self._lt_memory_bytes():.6g}; }}();")
        self.wl("    const size_t towers = cc->multiplicative_depth + 1 > ct->GetLevel() ? cc->multiplicative_depth + 1 - ct->GetLevel() : 1;")
        self.wl("    const double per = 2.0 * towers * cc->GetRingDimension() * sizeof(uint64_t) * sets;")
        self.wl("    size_t giants = static_cast<size_t>(budget / (per * bstep));")
        self.wl("    size_t chunk = std::max<size_t>(1, giants) * bstep;")
        self.wl("    return std::min(chunk, n);")
        self.wl("}")
        self.wl("inline std::vector<std::vector<double>> nb_lt_slice(const std::vector<std::vector<double>>& d, size_t k0, size_t n) {")
        self.wl("    return std::vector<std::vector<double>>(d.begin() + k0, d.begin() + std::min(d.size(), k0 + n));")
        self.wl("}")
        self.wl("inline Ciphertext<DCRTPoly> nb_linear_transform(const CryptoContext<DCRTPoly>& cc, const Ciphertext<DCRTPoly>& ct,")
        self.wl("                                                const std::vector<std::vector<double>>& d, uint32_t bstep) {")
        self.wl("    if (fideslib::BackendFromEnv() == fideslib::Backend::HAZE || d.empty())")
        self.wl("        return nb_linear_transform_loop(cc, ct, d, bstep);")
        self.wl("    const size_t chunk = nb_lt_chunk(cc, ct, 1, d.size(), bstep);")
        self.wl("    const nb_recipe::Diagonals* rc = nb_recipe::find(d);")
        self.wl("    const uint32_t level = ct->GetLevel() + (ct->GetNoiseScaleDeg() == 2 ? 1 : 0);")
        self.wl("    if (nb_recipe::on()) nb_recipe::emit(rc, d.size(), level, ct->GetSlots());")
        self.wl("    Ciphertext<DCRTPoly> y;")
        self.wl("    for (size_t k0 = 0; k0 < d.size(); k0 += chunk) {")
        self.wl("        auto part = nb_lt_slice(d, k0, chunk);")
        self.wl("        auto pts = nb_lt_encode(cc, ct, part);")
        self.wl("        for (size_t i = 0; i < pts.size(); ++i) nb_recipe::encoded(rc, k0 + i, level, ct->GetSlots(), &pts[i], part[i]);")
        self.wl("        auto r = ct->Clone();")
        self.wl("        cc->LinearTransformInPlace(r, static_cast<int>(part.size()), static_cast<int>(bstep), pts, 1, static_cast<int>(k0));")
        self.wl("        y = y ? cc->EvalAdd(y, r) : r;")
        self.wl("    }")
        self.wl("    return y;")
        self.wl("}")
        self.wl("inline std::vector<Ciphertext<DCRTPoly>> nb_linear_transforms(const CryptoContext<DCRTPoly>& cc, const Ciphertext<DCRTPoly>& ct,")
        self.wl("                                                              const std::vector<std::vector<std::vector<double>>>& sets, uint32_t bstep) {")
        self.wl("    bool same = !sets.empty() && !sets[0].empty();")
        self.wl("    for (auto& d : sets) same = same && d.size() == sets[0].size();")
        self.wl("    if (fideslib::BackendFromEnv() == fideslib::Backend::HAZE || !same)")
        self.wl("        return nb_linear_transforms_loop(cc, ct, sets, bstep);")
        self.wl("    const size_t n = sets[0].size(), chunk = nb_lt_chunk(cc, ct, sets.size(), n, bstep);")
        self.wl("    const uint32_t level = ct->GetLevel() + (ct->GetNoiseScaleDeg() == 2 ? 1 : 0);")
        self.wl("    std::vector<const nb_recipe::Diagonals*> rcs;")
        self.wl("    for (auto& d : sets) { rcs.push_back(nb_recipe::find(d)); if (nb_recipe::on()) nb_recipe::emit(rcs.back(), d.size(), level, ct->GetSlots()); }")
        self.wl("    std::vector<Ciphertext<DCRTPoly>> ys(sets.size());")
        self.wl("    for (size_t k0 = 0; k0 < n; k0 += chunk) {")
        self.wl("        std::vector<std::vector<Plaintext>> pts;")
        self.wl("        size_t len = 0;")
        self.wl("        for (size_t s = 0; s < sets.size(); ++s) {")
        self.wl("            auto part = nb_lt_slice(sets[s], k0, chunk); len = part.size(); pts.push_back(nb_lt_encode(cc, ct, part));")
        self.wl("            for (size_t i = 0; i < pts.back().size(); ++i) nb_recipe::encoded(rcs[s], k0 + i, level, ct->GetSlots(), &pts.back()[i], part[i]);")
        self.wl("        }")
        self.wl("        auto rs = cc->LinearTransformMany(ct, static_cast<int>(len), static_cast<int>(bstep), pts, 1, static_cast<int>(k0));")
        self.wl("        for (size_t t = 0; t < rs.size(); ++t) ys[t] = ys[t] ? cc->EvalAdd(ys[t], rs[t]) : rs[t];")
        self.wl("    }")
        self.wl("    return ys;")
        self.wl("}")
        self.blank()

    def _gen_utility_templates(self):
        """Generate utility template functions in the shared header."""
        # bsgs_diagonals and the recipes of linear_transform's diagonals
        for line in RECIPE_HELPERS.strip("\n").split("\n"):
            self.wl(line)
        self.blank()
        # read2vecs - binary file reader
        self.wl("// Utility: read a binary file into a vector of vectors")
        self.wl("template<typename T>")
        self.wl("std::vector<std::vector<T>> read2vecs(std::filesystem::path fname, int record_dim) {")
        self.indent()
        self.wl("std::ifstream file(fname, std::ios::binary);")
        self.wl('if (!file.is_open()) throw std::runtime_error("Cannot open " + fname.string());')
        self.wl("file.seekg(0, std::ios::end);")
        self.wl("auto nbytes = file.tellg();")
        self.wl("file.seekg(0, std::ios::beg);")
        self.wl("auto nrecords = nbytes / (record_dim * sizeof(T));")
        self.wl("std::vector<std::vector<T>> result(nrecords);")
        self.wl("for (auto& r : result) {")
        self.indent()
        self.wl("r.resize(record_dim);")
        self.wl("file.read(reinterpret_cast<char*>(r.data()), record_dim * sizeof(T));")
        self.dedent()
        self.wl("}")
        self.wl("if constexpr (std::is_same_v<T, double>) nb_recipe::note_source(fname, record_dim, result);")
        self.wl("return result;")
        self.dedent()
        self.wl("}")
        self.blank()

        # read1vec - read single vector from binary file
        self.wl("template<typename T>")
        self.wl("std::vector<T> read1vec(std::filesystem::path fname, int dim) {")
        self.indent()
        self.wl("auto vecs = read2vecs<T>(fname, dim);")
        self.wl("if (vecs.empty()) return {};")
        self.wl("return vecs[0];")
        self.dedent()
        self.wl("}")
        self.blank()

        # read_text_matrix - read space-separated text file into vector of vectors
        self.wl("// Utility: read a text file (space-separated) into a vector of vectors")
        self.wl("template<typename T>")
        self.wl("std::vector<std::vector<T>> read_text_matrix(std::filesystem::path fname, int record_dim) {")
        self.indent()
        self.wl("std::ifstream file(fname);")
        self.wl('if (!file.is_open()) throw std::runtime_error("Cannot open " + fname.string());')
        self.wl("std::vector<std::vector<T>> result;")
        self.wl("std::string line;")
        self.wl("while (std::getline(file, line)) {")
        self.indent()
        self.wl("if (line.empty()) continue;")
        self.wl("std::istringstream iss(line);")
        self.wl("std::vector<T> row;")
        self.wl("T val;")
        self.wl("while (iss >> val) row.push_back(val);")
        self.wl("if ((int)row.size() >= record_dim) row.resize(record_dim);")
        self.wl("result.push_back(std::move(row));")
        self.dedent()
        self.wl("}")
        self.wl("return result;")
        self.dedent()
        self.wl("}")
        self.blank()

        # write2disk - binary file writer
        self.wl("template<typename T>")
        self.wl("void write2disk(const std::vector<std::vector<T>>& data, std::filesystem::path fname) {")
        self.indent()
        self.wl("std::ofstream file(fname, std::ios::binary);")
        self.wl('if (!file.is_open()) throw std::runtime_error("Cannot open " + fname.string());')
        self.wl("for (const auto& r : data)")
        self.wl("  file.write(reinterpret_cast<const char*>(r.data()), r.size() * sizeof(T));")
        self.dedent()
        self.wl("}")
        self.blank()

        # write2disk overload for flat vector
        self.wl("template<typename T>")
        self.wl("void write2disk(const std::vector<T>& data, std::filesystem::path fname) {")
        self.indent()
        self.wl("std::ofstream file(fname, std::ios::binary);")
        self.wl('if (!file.is_open()) throw std::runtime_error("Cannot open " + fname.string());')
        self.wl("file.write(reinterpret_cast<const char*>(data.data()), data.size() * sizeof(T));")
        self.dedent()
        self.wl("}")
        self.blank()

        # transpose_matrix
        self.wl("template<typename T>")
        self.wl("std::vector<std::vector<T>> transpose_matrix(const std::vector<std::vector<T>>& m) {")
        self.indent()
        self.wl("if (m.empty()) return {};")
        self.wl("size_t rows = m.size(), cols = m[0].size();")
        self.wl("std::vector<std::vector<T>> result(cols, std::vector<T>(rows));")
        self.wl("for (size_t i = 0; i < rows; i++)")
        self.wl("  for (size_t j = 0; j < cols; j++) result[j][i] = m[i][j];")
        self.wl("return result;")
        self.dedent()
        self.wl("}")
        self.blank()

        # batch_rows - split matrix rows into batches
        self.wl("template<typename T>")
        self.wl("std::vector<std::vector<std::vector<T>>> batch_rows(")
        self.wl("    const std::vector<std::vector<T>>& data, size_t batch_size) {")
        self.indent()
        self.wl("std::vector<std::vector<std::vector<T>>> result;")
        self.wl("for (size_t i = 0; i < data.size(); i += batch_size) {")
        self.indent()
        self.wl("size_t end = std::min(i + batch_size, data.size());")
        self.wl("result.emplace_back(data.begin() + i, data.begin() + end);")
        self.dedent()
        self.wl("}")
        self.wl("return result;")
        self.dedent()
        self.wl("}")
        self.blank()

        # tile - repeat a vector to fill n slots
        self.wl("template<typename T>")
        self.wl("std::vector<T> tile(const std::vector<T>& v, size_t n) {")
        self.indent()
        self.wl("std::vector<T> result(n);")
        self.wl("for (size_t i = 0; i < n; i++) result[i] = v[i % v.size()];")
        self.wl("return result;")
        self.dedent()
        self.wl("}")
        self.blank()

        # prepend_column - prepend a value as first column to each row
        self.wl("template<typename T, typename V>")
        self.wl("std::vector<std::vector<T>> prepend_column(")
        self.wl("    const std::vector<std::vector<T>>& data, V val) {")
        self.indent()
        self.wl("std::vector<std::vector<T>> result;")
        self.wl("for (const auto& row : data) {")
        self.indent()
        self.wl("std::vector<T> r = {static_cast<T>(val)};")
        self.wl("r.insert(r.end(), row.begin(), row.end());")
        self.wl("result.push_back(r);")
        self.dedent()
        self.wl("}")
        self.wl("return result;")
        self.dedent()
        self.wl("}")
        self.blank()

        # scale_matrix - multiply all elements by a factor (always returns double)
        self.wl("template<typename T>")
        self.wl("std::vector<std::vector<std::vector<double>>> scale_batched(")
        self.wl("    const std::vector<std::vector<std::vector<T>>>& batches, double factor) {")
        self.indent()
        self.wl("std::vector<std::vector<std::vector<double>>> result;")
        self.wl("for (auto& batch : batches) {")
        self.wl("  result.push_back({});")
        self.wl("  for (auto& row : batch) {")
        self.wl("    result.back().push_back({});")
        self.wl("    for (auto& val : row) result.back().back().push_back(val * factor);")
        self.wl("  }")
        self.wl("}")
        self.wl("return result;")
        self.dedent()
        self.wl("}")
        self.blank()

        # slot_mask - create a plaintext mask vector
        # Null-safe EvalAdd: handles accumulation into uninitialized ciphertexts
        # Plaintext-reference runtime: slot-vector twins of the FHE ops.
        # Used only by generated <stage>_ref binaries (namespace nbref).
        self.wl("namespace nb_plain {")
        self.wl("struct NoCrypto {};  // inert stand-in for key/context fields")
        self.wl("using Slots = std::vector<double>;")
        self.wl("inline Slots add(Slots a, const Slots& b) {")
        self.wl("  if (a.size() < b.size()) a.resize(b.size(), 0.0);")
        self.wl("  for (size_t i = 0; i < b.size(); ++i) a[i] += b[i]; return a; }")
        self.wl("inline Slots add(Slots a, double s) { for (auto& x : a) x += s; return a; }")
        self.wl("inline Slots sub(Slots a, const Slots& b) {")
        self.wl("  if (a.size() < b.size()) a.resize(b.size(), 0.0);")
        self.wl("  for (size_t i = 0; i < b.size(); ++i) a[i] -= b[i]; return a; }")
        self.wl("inline Slots sub(Slots a, double s) { for (auto& x : a) x -= s; return a; }")
        self.wl("inline Slots mul(const Slots& a, const Slots& b) {")
        self.wl("  Slots r(std::min(a.size(), b.size()));")
        self.wl("  for (size_t i = 0; i < r.size(); ++i) r[i] = a[i] * b[i]; return r; }")
        self.wl("inline Slots mul(Slots a, double s) { for (auto& x : a) x *= s; return a; }")
        # A scalar on the left, as OpenFHE's EvalAdd/EvalSub/EvalMult(double, ct)
        self.wl("inline Slots add(double s, Slots a) { return add(std::move(a), s); }")
        self.wl("inline Slots sub(double s, Slots a) { for (auto& x : a) x = s - x; return a; }")
        self.wl("inline Slots mul(double s, Slots a) { return mul(std::move(a), s); }")
        self.wl("inline Slots nullsafe_add(const Slots& a, const Slots& b) {")
        self.wl("  return a.empty() ? b : add(a, b); }")
        self.wl("inline Slots negate(Slots a) { for (auto& x : a) x = -x; return a; }")
        self.wl("inline Slots rotate(Slots a, int k) {  // EvalRotate: +k rotates left")
        self.wl("  if (a.empty()) return a;")
        self.wl("  k = ((k % (int)a.size()) + (int)a.size()) % (int)a.size();")
        self.wl("  std::rotate(a.begin(), a.begin() + k, a.end()); return a; }")
        self.wl("inline Slots slot_sum(const Slots& a, size_t n) {  // EvalSum semantics")
        self.wl("  double s = 0.0;")
        self.wl("  for (size_t i = 0; i < std::min(n, a.size()); ++i) s += a[i];")
        self.wl("  return Slots(a.empty() ? n : a.size(), s); }")
        self.wl("// linear_transform: sum_g rotate(sum_b rotate(x, b) * d[g*bstep + b], g*bstep)")
        self.wl("inline Slots linear_transform(const Slots& x, const std::vector<Slots>& d, uint32_t bstep) {")
        self.wl("  Slots y;")
        self.wl("  for (size_t g = 0; g * bstep < d.size(); ++g) {")
        self.wl("    Slots part;")
        self.wl("    for (size_t b = 0; b < bstep && g * bstep + b < d.size(); ++b)")
        self.wl("      part = nullsafe_add(part, mul(rotate(x, (int)b), d[g * bstep + b]));")
        self.wl("    y = nullsafe_add(y, g == 0 ? part : rotate(part, (int)(g * bstep)));")
        self.wl("  }")
        self.wl("  return y; }")
        self.wl("inline std::vector<Slots> linear_transforms(const Slots& x, const std::vector<std::vector<Slots>>& sets, uint32_t bstep) {")
        self.wl("  std::vector<Slots> r; for (auto& d : sets) r.push_back(linear_transform(x, d, bstep)); return r; }")
        self.wl("template <typename F> inline Slots apply(Slots a, F f) {")
        self.wl("  for (auto& x : a) x = f(x); return a; }")
        self.wl("inline Slots read_slots(const std::filesystem::path& p) {")
        self.wl("  std::ifstream f(p, std::ios::binary);")
        self.wl('  if (!f.is_open()) throw std::runtime_error("cannot open " + p.string());')
        self.wl("  f.seekg(0, std::ios::end); auto n = f.tellg() / sizeof(double);")
        self.wl("  f.seekg(0, std::ios::beg); Slots v(n);")
        self.wl("  f.read(reinterpret_cast<char*>(v.data()), n * sizeof(double)); return v; }")
        self.wl("inline void write_slots(const std::filesystem::path& p, const Slots& v) {")
        self.wl("  std::filesystem::create_directories(p.parent_path());")
        self.wl("  std::ofstream f(p, std::ios::binary);")
        self.wl("  f.write(reinterpret_cast<const char*>(v.data()), v.size() * sizeof(double)); }")
        self.wl("}  // namespace nb_plain")
        self.blank()

        self.wl("inline Ciphertext<DCRTPoly> NullSafeEvalAdd(")
        self.wl("    CryptoContext<DCRTPoly> cc, Ciphertext<DCRTPoly> a, Ciphertext<DCRTPoly> b) {")
        self.indent()
        self.wl("if (a == nullptr) return b;")
        self.wl("return cc->EvalAdd(a, b);")
        self.dedent()
        self.wl("}")
        self.blank()

        self.wl("inline std::vector<double> slot_mask(size_t n_slots, size_t n_cols,")
        self.wl("                                     size_t row_start, size_t row_end) {")
        self.indent()
        self.wl("std::vector<double> mask(n_slots, 0.0);")
        self.wl("for (size_t col = 0; col < n_cols; col++)")
        self.wl("  for (size_t row = row_start; row < row_end; row++)")
        self.wl("    mask[col + row * n_cols] = 1.0;")
        self.wl("return mask;")
        self.dedent()
        self.wl("}")
        self.blank()

        # root - project root directory
        self.wl("inline std::filesystem::path root() {")
        self.indent()
        self.wl("// Returns the project root directory")
        self.wl('auto p = std::filesystem::current_path();')
        self.wl("return p;")
        self.dedent()
        self.wl("}")
        self.blank()

        # vector_union - merge multiple int vectors into sorted unique set
        self.wl("template<typename T>")
        self.wl("std::vector<T> vector_union(std::vector<std::vector<T>>& vecs) {")
        self.indent()
        self.wl("std::set<T> s;")
        self.wl("for (const auto& v : vecs) s.insert(v.begin(), v.end());")
        self.wl("return std::vector<T>(s.begin(), s.end());")
        self.dedent()
        self.wl("}")

    # ===== Shared implementation =====

    def _gen_shared_impl(self) -> str:
        self.out = io.StringIO()
        self.wl("// Auto-generated by nbc from .niob source files")
        self.wl('#include "nb_shared.h"')
        self.blank()

        for module in self.module_order:
            self._open_namespace(module)
            for fn in self.shared_fns:
                if fn.module != module:
                    continue
                # Skip extern wrapper functions — their body is a single extern_call
                if self._is_extern_wrapper(fn):
                    continue
                self._current_fn = fn
                self._local_var_cpp_types.clear()
                self._declared_vars.clear()
                self._enc_vars.clear()
                self._plain_vars.clear()
                self._wire_vars.clear()
                self._gen_fn_impl(fn, with_cc=self._fn_uses_fhe(fn))
                self._current_fn = None
                self.blank()

            # Generate load_kitnet_model if KitNETModel struct exists
            if any(s.name == "KitNETModel" and s.module == module
                   for s in self.structs):
                self._gen_load_kitnet_model()
                self.blank()
            self._close_namespace(module)

        return self.out.getvalue()

    def _gen_load_kitnet_model(self):
        """Generate load_kitnet_model() that reads the KitNET binary model format."""
        self.wl("KitNETModel load_kitnet_model(std::filesystem::path path) {")
        self.indent()
        self.wl("KitNETModel m;")
        self.wl("std::ifstream f(path, std::ios::binary);")
        self.wl('if (!f.is_open()) throw std::runtime_error("Cannot open model: " + path.string());')
        self.blank()
        # Phase 1: Header (7 x uint16)
        self.wl("// Read header (7 x uint16)")
        self.wl("uint16_t hdr[7];")
        self.wl("f.read(reinterpret_cast<char*>(hdr), sizeof(hdr));")
        self.wl("m.header.num_ae  = hdr[0];")
        self.wl("m.header.num_feat = hdr[1];")
        self.wl("m.header.vis_ae  = hdr[2];")
        self.wl("m.header.hid_ae  = hdr[3];")
        self.wl("m.header.vis_ad  = hdr[4];")
        self.wl("m.header.hid_ad  = hdr[5];")
        self.wl("m.header.apx_ord = hdr[6];")
        self.blank()
        # Phase 2: Chebyshev coefficients
        self.wl("// Read sigmoid coefficients (apx_ord+1 doubles, first doubled)")
        self.wl("for (int i = 0; i <= m.header.apx_ord; i++) {")
        self.indent()
        self.wl("double v; f.read(reinterpret_cast<char*>(&v), sizeof(v));")
        self.wl("m.sig_coeffs.push_back(i == 0 ? 2.0 * v : v);")
        self.dedent()
        self.wl("}")
        self.wl("// Read tanh coefficients (apx_ord+1 doubles)")
        self.wl("for (int i = 0; i <= m.header.apx_ord; i++) {")
        self.indent()
        self.wl("double v; f.read(reinterpret_cast<char*>(&v), sizeof(v));")
        self.wl("m.tanh_coeffs.push_back(v);")
        self.dedent()
        self.wl("}")
        self.blank()
        # Phase 3: Feature maps
        self.wl("// Read feature maps (num_ae x vis_ae x uint16)")
        self.wl("m.feature_map.resize(m.header.num_ae);")
        self.wl("for (int i = 0; i < m.header.num_ae; i++) {")
        self.indent()
        self.wl("for (int j = 0; j < m.header.vis_ae; j++) {")
        self.indent()
        self.wl("uint16_t idx; f.read(reinterpret_cast<char*>(&idx), sizeof(idx));")
        self.wl("m.feature_map[i].push_back(idx);")
        self.dedent()
        self.wl("}")
        self.dedent()
        self.wl("}")
        self.blank()
        # Phase 4: Autoencoders
        self.wl("// Read autoencoder weights")
        self.wl("m.ensemble.resize(m.header.num_ae);")
        self.wl("for (int k = 0; k < m.header.num_ae; k++) {")
        self.indent()
        self.wl("auto& ae = m.ensemble[k];")
        self.wl("ae.n_visible = m.header.vis_ae;")
        self.wl("ae.n_hidden = m.header.hid_ae;")
        self.wl("ae.W.resize(ae.n_visible, std::vector<double>(ae.n_hidden));")
        self.wl("for (uint32_t i = 0; i < ae.n_visible; i++)")
        self.indent()
        self.wl("for (uint32_t j = 0; j < ae.n_hidden; j++)")
        self.indent()
        self.wl("f.read(reinterpret_cast<char*>(&ae.W[i][j]), sizeof(double));")
        self.dedent()
        self.dedent()
        self.wl("ae.hbias.resize(ae.n_hidden);")
        self.wl("f.read(reinterpret_cast<char*>(ae.hbias.data()), ae.n_hidden * sizeof(double));")
        self.wl("ae.rbias.resize(ae.n_visible);")
        self.wl("f.read(reinterpret_cast<char*>(ae.rbias.data()), ae.n_visible * sizeof(double));")
        self.dedent()
        self.wl("}")
        self.blank()
        # Phase 5: Anomaly detector
        self.wl("// Read anomaly detector weights")
        self.wl("auto& ad = m.detector;")
        self.wl("ad.vis_dim = m.header.vis_ad;")
        self.wl("ad.hid_dim = m.header.hid_ad;")
        self.wl("ad.W.resize(ad.vis_dim, std::vector<double>(ad.hid_dim));")
        self.wl("for (uint32_t i = 0; i < ad.vis_dim; i++)")
        self.indent()
        self.wl("for (uint32_t j = 0; j < ad.hid_dim; j++)")
        self.indent()
        self.wl("f.read(reinterpret_cast<char*>(&ad.W[i][j]), sizeof(double));")
        self.dedent()
        self.dedent()
        self.wl("ad.hbias.resize(ad.hid_dim);")
        self.wl("f.read(reinterpret_cast<char*>(ad.hbias.data()), ad.hid_dim * sizeof(double));")
        self.wl("ad.rbias.resize(ad.vis_dim);")
        self.wl("f.read(reinterpret_cast<char*>(ad.rbias.data()), ad.vis_dim * sizeof(double));")
        self.blank()
        self.wl("return m;")
        self.dedent()
        self.wl("}")

    # ===== Stage file =====

    def _gen_stage_file(self, stage: StageInfo) -> str:
        self.out = io.StringIO()
        self.wl(f"// Auto-generated by nbc — stage: {stage.name}")
        self.wl(f"// Domain: {stage.domain.value}")
        self.wl("// DO NOT EDIT — changes will be overwritten")
        self.blank()
        self.wl('#include "nb_shared.h"')
        self.blank()

        if stage.hardware:
            self.wl(f'#include "{NIOBIUM_INCLUDE}"')
            self.blank()
            # File-scope hollow-recording flag, set from main()'s --hollow flag
            # and read by the recording bracket injected into the stage function.
            self.wl("static bool _nb_hollow_record = false;")
            self.blank()

        # The stages this stage calls (a schedule of stages, docs/STAGE_SCHEDULE.md)
        # are compiled into its binary as ordinary functions: no recording
        # bracket of their own, their defaults on a declaration.
        for callee in self._called_stages(stage):
            if callee.domain != stage.domain:
                raise CodegenError(
                    f"stage {stage.name!r} calls the {callee.domain.value} stage "
                    f"{callee.name!r}: a stage calls only stages of its own domain")
            self._current_fn = callee.fn
            self._current_stage_hardware = False
            self._current_stage_domain = callee.domain
            self._local_var_cpp_types.clear()
            self._declared_vars.clear()
            self._enc_vars.clear()
            self._plain_vars.clear()
            self._wire_vars.clear()
            self._open_namespace(callee.fn.module)
            with_cc = callee.domain == Domain.SERVER
            self._gen_fn_decl(callee.fn, with_cc=with_cc, emit_defaults=True)
            self.w(";\n")
            self._gen_fn_impl(callee.fn, with_cc=with_cc)
            self.blank()
            self._close_namespace(callee.fn.module)

        # Generate the stage function body. While the stage's own body is being
        # emitted, _current_stage_hardware drives tag_input() injection after
        # each input load() (see _gen_let_stmt).
        self._current_fn = stage.fn
        self._current_stage_hardware = bool(stage.hardware)
        self._current_stage_domain = stage.domain
        self._hw_stage_saves = []
        self._local_var_cpp_types.clear()
        self._declared_vars.clear()
        self._enc_vars.clear()
        self._plain_vars.clear()
        self._wire_vars.clear()
        self._open_namespace(stage.fn.module)
        self._gen_fn_impl(stage.fn, with_cc=(stage.domain == Domain.SERVER))
        self._current_stage_hardware = False
        self._current_fn = None
        self.blank()
        self._close_namespace(stage.fn.module)

        # Generate main()
        self._gen_main(stage)

        return self.out.getvalue()

    # ===== main() generation =====

    # Constructs whose cleartext twin we cannot generate (external C++,
    # stateful helpers without plain equivalents, key generation).
    REF_FORBIDDEN_FNS = {"extern_call", "slot_replicator", "running_sums",
                         "load_model", "mul_monomial", "load_all", "keygen",
                         "compress", "mul_coeffs", "encrypt_coeffs", "decrypt_coeffs"}

    def _collect_called_fns(self, fn, acc: dict):
        if not fn.body:
            return
        for node in self._walk_ast(fn.body):
            if isinstance(node, ast.CallExpr) and isinstance(node.func, ast.Ident):
                name = node.func.name
                target = self._fn_sigs.get(name)
                if target is not None and name not in acc:
                    acc[name] = target
                    self._collect_called_fns(target, acc)

    def _called_stages(self, stage: StageInfo) -> list[StageInfo]:
        """The other stages `stage` calls, directly or through a stage it
        calls, every callee before its callers."""
        by_name = {self._decl_name(s.fn): s for s in self.stages}
        seen = {self._decl_name(stage.fn)}
        order: list[StageInfo] = []

        def visit(fn):
            for node in self._walk_ast(fn.body) if fn.body else ():
                if isinstance(node, ast.CallExpr) and isinstance(node.func, ast.Ident):
                    callee = by_name.get(node.func.name)
                    if callee is not None and node.func.name not in seen:
                        seen.add(node.func.name)
                        visit(callee.fn)
                        order.append(callee)
        visit(stage.fn)
        return order

    def _stage_ref_supported(self, stage: StageInfo):
        """Can a cleartext reference twin be generated for this stage?
        Returns (ok, reason)."""
        if self._called_stages(stage):
            return False, "a call to a stage"
        fns = {stage.fn.name: stage.fn}
        self._collect_called_fns(stage.fn, fns)
        for fn in fns.values():
            if not fn.body:
                continue
            for node in self._walk_ast(fn.body):
                if (isinstance(node, ast.CallExpr)
                        and isinstance(node.func, ast.Ident)
                        and node.func.name in self.REF_FORBIDDEN_FNS):
                    return False, node.func.name
                if isinstance(node, ast.MethodCall) and node.method == "replicate":
                    return False, "replicate"
        return True, None

    def _gen_stage_file_ref(self, stage: StageInfo) -> str:
        """Cleartext reference twin of a stage: the SAME .niob code compiled
        with plaintext semantics (enc<T> -> slot vectors, FHE ops ->
        elementwise arithmetic, chebyshev -> the true function, wire IO ->
        {field}.ref.bin raw-double files). Running the _ref pipeline gives
        the ground-truth values the encrypted pipeline is verified against."""
        self.out = io.StringIO()
        self._plain_mode = True
        try:
            self.wl(f"// Auto-generated by nbc — CLEARTEXT REFERENCE for stage: {stage.name}")
            self.wl("// Same circuit, plaintext semantics. No crypto, no keys, no Niobium.")
            self.wl("// DO NOT EDIT — changes will be overwritten")
            self.blank()
            self.wl('#include "nb_shared.h"')
            self.blank()
            self.wl("namespace nbref {")
            self.blank()
            # Plain twins of every FHE-using user function the stage calls.
            called = {}
            self._collect_called_fns(stage.fn, called)
            twin_fns = [f for f in called.values()
                        if self._fn_uses_fhe(f) and not self._is_extern_wrapper(f)]
            # Each module is mirrored as nbref::<module>: the wire aliases
            # and the twins of that module's functions live there, and a
            # using-directive makes the module's untwinned declarations
            # (path helpers, enums, structs) reachable through the same
            # `<module>::name` the canonical references carry. The root
            # module without a name is mirrored by nbref itself, as before.
            for module in self.module_order:
                self._open_namespace(module)
                if module:
                    self.wl(f"using namespace ::{module};")
                    self.blank()
                # Wire names refer to their plaintext twins inside this namespace.
                for w in self.wires:
                    if w.module == module:
                        self.wl(f"using {w.name} = ::{self._decl_name(w)}Ref;")
                self.blank()

                mod_twins = [f for f in twin_fns if f.module == module]
                for fn in mod_twins:
                    self._gen_fn_decl(fn, with_cc=False)
                    self.w(";\n")
                self.blank()
                for fn in mod_twins:
                    self._current_fn = fn
                    self._local_var_cpp_types.clear()
                    self._declared_vars.clear()
                    self._enc_vars.clear()
                    self._plain_vars.clear()
                    self._wire_vars.clear()
                    self._gen_fn_impl(fn, with_cc=False)
                    self._current_fn = None
                    self.blank()

                if stage.fn.module == module:
                    # The stage function itself.
                    self._current_fn = stage.fn
                    self._current_stage_hardware = False
                    self._local_var_cpp_types.clear()
                    self._declared_vars.clear()
                    self._enc_vars.clear()
                    self._plain_vars.clear()
                    self._wire_vars.clear()
                    self._gen_fn_impl(stage.fn, with_cc=False)
                    self._current_fn = None
                    self.blank()
                self._close_namespace(module)
            self.wl("}  // namespace nbref")
            self.blank()

            # main(): same CLI, call the twin, serialize the plain result.
            self.wl("int main(int argc, char* argv[]) {")
            self.indent()
            self._gen_main_arg_parsing(stage, hardware=False)

            call_args = []
            for p in stage.fn.params:
                call_args.append(p.name if p.name != "batch_id" else "batch_id")
            has_return = self._fn_has_return(stage.fn)
            args_str = ", ".join(call_args)
            twin = f"nbref::{self._decl_name(stage.fn)}"
            if has_return:
                self.wl(f"auto result = {twin}({args_str});")
                self._gen_result_serialization(stage)
            else:
                self.wl(f"{twin}({args_str});")
            self.blank()
            self.wl("return 0;")
            self.dedent()
            self.wl("}")
            return self.out.getvalue()
        finally:
            self._plain_mode = False
            self._current_stage_hardware = False

    def _gen_main(self, stage: StageInfo):
        self.wl("int main(int argc, char* argv[]) {")
        self.indent()
        self._gen_main_arg_parsing(stage, hardware=bool(stage.hardware))
        self._gen_main_body_after_args(stage)

    def _gen_main_arg_parsing(self, stage: StageInfo, hardware: bool):

        # init() consumes Niobium-specific flags (--hollow, --no-ring-dim-check,
        # ...) and compacts argv, so it must run before the positional argument
        # parsing below — otherwise a Niobium flag would be misread as a
        # positional value.
        if hardware:
            self.wl("niobium::compiler().init(argc, argv);")
            self.blank()

        # Argument parsing
        self.wl("if (argc < 2 || !std::isdigit(argv[1][0])) {")
        self.indent()
        self.wl(f'std::cout << "Usage: " << argv[0] << " instance-size [options]\\n";')
        self.wl(f'std::cout << "  Instance-size: 0-4\\n";')
        self.wl("return 0;")
        self.dedent()
        self.wl("}")
        self.blank()

        has_instance_param = any(
            p.name == "inst" or (p.type_ann and isinstance(p.type_ann, ast.NamedType)
                                  and base_name(p.type_ann.name) == "Instance")
            for p in stage.fn.params
        )

        if has_instance_param:
            # Find the enum type used by instance() function, in the module
            # that declares the stage's Instance type (main() sits outside
            # the namespace, so the helpers it calls are qualified).
            module = self._instance_module(stage)
            if module is None:
                module = stage.fn.module
            size_enum = fqn(module, "InstanceSize")  # default
            inst_fn = next((f for f in self.shared_fns
                            if f.name == "instance" and f.module == module), None)
            if inst_fn and inst_fn.params:
                p0_type = inst_fn.params[0].type_ann
                if isinstance(p0_type, ast.NamedType):
                    size_enum = p0_type.name
            self.wl(f"auto size = static_cast<{size_enum}>(std::stoi(argv[1]));")
            self.wl(f"auto inst = {fqn(module, 'instance')}(size);")
            self.blank()

        # Parse bool flags
        bool_params = [p for p in stage.fn.params
                       if p.type_ann and isinstance(p.type_ann, ast.PrimitiveType)
                       and p.type_ann.name == "bool"]
        # Extra flags for hardware stages. --hollow skips expensive polynomial
        # math during recording (structure + probes preserved); replay then
        # reconstructs the real values via the FHETCH simulator. init() above
        # already consumed --hollow from argv, so read it back from the
        # compiler instead of parsing it here.
        if hardware:
            self.wl("bool hollow_record = niobium::compiler().is_hollow_mode();")
        for bp in bool_params:
            self.wl(f"bool {bp.name} = false;")

        self.wl("for (int i = 2; i < argc; i++) {")
        self.indent()
        self.wl("std::string arg = argv[i];")
        for bp in bool_params:
            self.wl(f'if (arg == "--{bp.name}") {{ {bp.name} = true; }}')
        self.dedent()
        self.wl("}")
        self.blank()

        # Parse positional params (after instance-size) that aren't bool/inst
        pos_idx = 2  # argv[1] is instance-size
        for p in stage.fn.params:
            if p.name == "inst" or p.name == "batch_id":
                continue
            if p.type_ann and isinstance(p.type_ann, ast.PrimitiveType) and p.type_ann.name == "bool":
                continue
            if p.type_ann and isinstance(p.type_ann, ast.NamedType):
                # Enum parameter — parse as int and cast
                enum_name = p.type_ann.name
                if any(self._decl_name(e) == enum_name for e in self.enums):
                    if p.default is not None:
                        self.wl(f"{enum_name} {p.name} = static_cast<{enum_name}>((argc > {pos_idx}) ? std::stoi(argv[{pos_idx}]) : {self._expr_to_cpp(p.default)});")
                    else:
                        self.wl(f"{enum_name} {p.name} = static_cast<{enum_name}>(std::stoi(argv[{pos_idx}]));")
                    pos_idx += 1
                    continue
            if p.type_ann and isinstance(p.type_ann, ast.PrimitiveType):
                ptype = p.type_ann.name
                if ptype in ("f64", "f32", "double"):
                    default = self._expr_to_cpp(p.default) if p.default is not None else "0.0"
                    self.wl(f"double {p.name} = (argc > {pos_idx}) ? std::stod(argv[{pos_idx}]) : {default};")
                    pos_idx += 1
                    continue
                if ptype in ("u32", "i32", "u64", "i64", "int"):
                    default = self._expr_to_cpp(p.default) if p.default is not None else "0"
                    self.wl(f"int {p.name} = (argc > {pos_idx}) ? std::stoi(argv[{pos_idx}]) : {default};")
                    pos_idx += 1
                    continue

        # Parse batch_id if present
        batch_param = next((p for p in stage.fn.params if p.name == "batch_id"), None)
        if batch_param:
            self.wl("if (argc < 3 || !std::isdigit(argv[2][0])) {")
            self.indent()
            self.wl('std::cerr << "Missing batch_id argument\\n";')
            self.wl("return 1;")
            self.dedent()
            self.wl("}")
            self.wl("int batch_id = std::stoi(argv[2]);")
            self.blank()

    def _gen_main_body_after_args(self, stage: StageInfo):
        # Niobium hardware init
        if stage.hardware:
            self._gen_niobium_init(stage)

        # Key loading for @server stages
        if stage.domain == Domain.SERVER:
            self._gen_key_loading(stage)

        # Hand the --hollow flag to the recording bracket inside the stage
        # function (start() is emitted there, after the input loads, so inputs
        # are tagged before recording begins).
        if stage.hardware:
            self.wl("_nb_hollow_record = hollow_record;")
            self.blank()

        # Call the stage function
        call_args = []
        for p in stage.fn.params:
            if p.name == "inst":
                call_args.append("inst")
            elif p.name == "batch_id":
                call_args.append("batch_id")
            elif p.type_ann and isinstance(p.type_ann, ast.PrimitiveType) and p.type_ann.name == "bool":
                call_args.append(p.name)
            else:
                call_args.append(p.name)

        # Server stages get cc as first arg
        if stage.domain == Domain.SERVER:
            call_args = ["cc"] + call_args

        fn_name = self._decl_name(stage.fn)
        args_str = ", ".join(call_args)

        has_return = self._fn_has_return(stage.fn)
        if stage.hardware:
            # Record/replay gate — mirrors the canonical client integration
            # (fetch-by-similarity NIOBIUM_INTEGRATION.md): ALL FHE ops run only
            # on the record pass, which serializes OpenFHE's own result; a
            # cache-valid run executes ZERO FHE ops and reconstructs the output
            # from the cached trace via replay()/result().
            self.wl("const bool _nb_replaying = niobium::compiler().is_cache_valid();")
            if has_return:
                wire = self._stage_result_wire(stage)
                result_type = self._decl_name(wire) if wire else "Ciphertext<DCRTPoly>"
                self.wl(f"{result_type} result;")
            self.wl("if (!_nb_replaying) {")
            self.indent()
            if has_return:
                self.wl(f"result = {fn_name}({args_str});")
            else:
                self.wl(f"{fn_name}({args_str});")
            if has_return:
                self._gen_result_io(stage, "probe")
            self.wl("niobium::compiler().stop();")
            self.wl("niobium::compiler().enable_hollow_mode(false);")
            self.dedent()
            self.wl("} else {")
            self.indent()
            self.wl('std::cout << "[nb] Cached trace found — replaying (no FHE ops)" << std::endl;')
            self.wl("if (!niobium::compiler().replay()) {")
            self.indent()
            self.wl('std::cerr << "[ERROR] FHETCH replay failed!" << std::endl;')
            self.wl("return 1;")
            self.dedent()
            self.wl("}")
            if has_return:
                self._gen_result_io(stage, "rehydrate")
            # Reconstruct every save()d output: the stage body never runs on a
            # cache-valid run, so each recorded probe is fetched via result()
            # and written to the same file the record pass saved it to.
            # A save() made in loops is rehydrated by the same loops: one
            # result() per iteration, by the per-iteration probe name.
            for sv in self._hw_stage_saves:
                self.wl("{")
                self.indent()
                for f in sv["loops"]:
                    self.wl(f"for (auto {f['var']} = {f['start']}; "
                            f"{f['var']} {f['op']} {f['end']}; {f['var']}++) {{")
                    self.indent()
                name = self._hw_probe_name_cpp(sv["name"], sv["loops"])
                self.wl("Ciphertext<DCRTPoly> _hw_ct;")
                self.wl(f"if (!niobium::compiler().result(cc, {name}, _hw_ct)) {{")
                self.indent()
                self.wl(f'std::cerr << "[ERROR] Result retrieval failed for \'" '
                        f'<< {name} << "\'!" << std::endl;')
                self.wl("return 1;")
                self.dedent()
                self.wl("}")
                if sv["field"]:
                    self.wl(f"auto _dir = fs::path({sv['path']});")
                    self.wl("fs::create_directories(_dir);")
                    self.wl(f'Serial::SerializeToFile(_dir / "{sv["field"]}", '
                            f"_hw_ct, SerType::BINARY);")
                else:
                    self.wl(f"auto _dir = fs::path({sv['path']});")
                    self.wl("fs::create_directories(_dir.parent_path());")
                    self.wl("Serial::SerializeToFile(_dir, _hw_ct, SerType::BINARY);")
                for _ in sv["loops"]:
                    self.dedent()
                    self.wl("}")
                self.dedent()
                self.wl("}")
            self.dedent()
            self.wl("}")
        else:
            if has_return:
                self.wl(f"auto result = {fn_name}({args_str});")
            else:
                self.wl(f"{fn_name}({args_str});")

        # Save result — on a record run this is OpenFHE's own output; on a
        # replay run it was reconstructed from the cached trace.
        if has_return:
            self._gen_result_serialization(stage)

        if self._fideslib:
            # Every ciphertext written by save() or the result wire was
            # queued (see nb_fideslib.h): the haze engine reads all marked
            # outputs back in one flush, after which nothing may be computed.
            self.blank()
            self.wl("nb_fideslib::flush_outputs();")
        self.blank()
        self.wl("return 0;")
        self.dedent()
        self.wl("}")

    def _walk_ast(self, node):
        """Yield every AST (dataclass) node in the subtree, recursing through
        lists/tuples. Used to find constructs anywhere in a function body,
        regardless of nesting (if/else, match arms, loops)."""
        if is_dataclass(node):
            yield node
            for f in fields(node):
                yield from self._walk_ast(getattr(node, f.name))
        elif isinstance(node, (list, tuple)):
            for item in node:
                yield from self._walk_ast(item)

    def _scheme_overrides(self, fn: ast.FnDecl | None):
        """Return a list of named-arg dicts for every scheme.override(...) call
        anywhere in fn's body (recursively)."""
        out = []
        if fn is None or not fn.body:
            return out
        for node in self._walk_ast(fn.body):
            if isinstance(node, ast.MethodCall) and node.method == "override":
                out.append({a.name: a.value for a in node.args if a.name})
        return out

    def _fn_has_scheme_override(self, fn: ast.FnDecl | None = None) -> bool:
        """True if fn contains a scheme.override(security: not_set) anywhere."""
        for ov in self._scheme_overrides(fn):
            v = ov.get("security")
            if isinstance(v, ast.Ident) and v.name == "not_set":
                return True
        return False

    def _fn_depth_override(self, fn: ast.FnDecl | None = None):
        """Return the AST expr for a scheme.override(depth: X) if present, else None."""
        for ov in self._scheme_overrides(fn):
            if "depth" in ov:
                return ov["depth"]
        return None

    def _scheme_depth(self) -> int:
        """Static multiplicative depth declared in the scheme block."""
        if self.scheme:
            for f in self.scheme.fields:
                if f.key == "depth":
                    return int(str(f.value).split()[0])
        return 23

    def _bootstrap_budget(self) -> int:
        """Per-half level budget of the bootstrap (scheme `bootstrap_budget`,
        default 3): levels spent by CoeffsToSlots and by SlotsToCoeffs."""
        if self.scheme:
            for f in self.scheme.fields:
                if f.key == "bootstrap_budget":
                    return int(str(f.value).split()[0])
        return 3

    def _scheme_field(self, key: str):
        if self.scheme:
            for f in self.scheme.fields:
                if f.key == key:
                    return f.value
        return None

    def _lt_mode(self) -> str:
        """How linear_transform runs on fideslib (scheme `linear_transform`):
        `fused` (default), the facade's prepared transform with the diagonals
        encoded on the device, or `loop`, one diagonal at a time on the host,
        slower but with the least device memory, or `chained`, the loop with
        rotation keys for 1 and bstep only, each giant step's diagonals
        encoded on the device as one batch. OpenFHE always loops."""
        v = self._scheme_field("linear_transform")
        mode = "fused" if v is None else str(v).split()[0]
        if mode not in ("fused", "loop", "chained"):
            raise CodegenError(f"scheme linear_transform: {mode}: fused, loop or chained")
        return mode

    def _lt_memory_bytes(self) -> float:
        """Device memory one fused linear_transform call may hold in diagonals
        (scheme `linear_transform_memory: N GB` or `N MB`, N an integer, default
        6 GB);
        a larger product runs in chunks of whole giant steps."""
        v = self._scheme_field("linear_transform_memory")
        if v is None:
            return 6e9
        parts = str(v).split()
        unit = parts[1].upper() if len(parts) > 1 else "GB"
        if unit not in ("GB", "MB"):
            raise CodegenError(f"scheme linear_transform_memory: {v}: N GB or N MB")
        n = float(parts[0]) * (1e9 if unit == "GB" else 1e6)
        if n <= 0:
            raise CodegenError("scheme linear_transform_memory must be positive")
        return n

    def _lt_encode(self) -> str:
        """Where a chained linear_transform encodes its diagonals (scheme
        `linear_transform_encode: device` (default) or `host`). NB_LT_ENCODE
        overrides it at run time."""
        v = self._scheme_field("linear_transform_encode")
        if v is None:
            return "device"
        v = str(v).split()[0]
        if v not in ("device", "host"):
            raise CodegenError(f"scheme linear_transform_encode: {v}: device or host")
        return v

    def _lt_batch(self) -> int:
        """Diagonals a chained linear_transform encodes on the device at once
        (scheme `linear_transform_batch: N`, N >= 0; default 0, a whole giant
        step). NB_LT_BATCH overrides it at run time."""
        v = self._scheme_field("linear_transform_batch")
        if v is None:
            return 0
        try:
            n = int(str(v).split()[0])
        except ValueError:
            raise CodegenError(f"scheme linear_transform_batch: {v}: a whole number of diagonals")
        if n < 0:
            raise CodegenError("scheme linear_transform_batch must be 0 (a whole giant step) or positive")
        return n

    def _bootstrap_iterations(self) -> int:
        """Iterations of a bootstrap (scheme `bootstrap_iterations`, default 1).
        2 is OpenFHE's iterative bootstrap: the first refresh's error, scaled
        by 2^precision, is refreshed again and subtracted, which gains about
        `precision` bits for one more bootstrap and one more level. Static
        like the budget: keygen reserves the level."""
        v = self._scheme_field("bootstrap_iterations")
        if v is None:
            return 1
        n = int(str(v).split()[0])
        if n not in (1, 2):
            raise CodegenError(
                f"scheme bootstrap_iterations: {n}: OpenFHE's CKKS bootstrap "
                "runs 1 or 2 iterations")
        return n

    def _bootstrap_precision(self) -> int | None:
        """Bits of precision of a single bootstrap, the scale of the error
        the second iteration refreshes (scheme `bootstrap_precision: N bits`).
        Measure it (OpenFHE's iterative-ckks-bootstrapping example) and pass
        a few bits less: too high and the scaled error overflows."""
        v = self._scheme_field("bootstrap_precision")
        if v is None:
            return None
        n = int(str(v).split()[0])
        if n <= 0:
            raise CodegenError("scheme bootstrap_precision must be positive")
        return n

    def _gen_bootstrap_call(self, expr: ast.CallExpr, ct: str) -> str:
        """bootstrap(ct [, iterations: N] [, precision: P]): the scheme's
        iterations and precision unless the call names its own. A call may
        use fewer iterations than the scheme (a cheap refresh where the
        precision does not matter), never more: keygen sized the depth."""
        named = {a.name: a.value for a in expr.args if a.name}
        unknown = sorted(set(named) - {"iterations", "precision"})
        if unknown:
            raise CodegenError(
                f"bootstrap(): unknown argument {unknown[0]!r} "
                "(iterations: N, precision: P)")
        iters = self._bootstrap_iterations()
        prec = self._bootstrap_precision()
        if "iterations" in named:
            v = named["iterations"]
            if not isinstance(v, ast.IntLiteral) or v.value not in (1, 2):
                raise CodegenError("bootstrap(iterations: N): N is the literal 1 or 2")
            if v.value > iters:
                raise CodegenError(
                    f"bootstrap(iterations: {v.value}) needs bootstrap_iterations: "
                    f"{v.value} in the scheme block: key generation reserves "
                    "the extra level")
            iters = v.value
        if "precision" in named:
            v = named["precision"]
            if not isinstance(v, ast.IntLiteral) or v.value <= 0:
                raise CodegenError("bootstrap(precision: P): P is a positive integer literal")
            prec = v.value
        if iters == 1:
            return f"cc->EvalBootstrap({ct})"
        if prec is None:
            raise CodegenError(
                "a 2-iteration bootstrap needs the precision of a single one: "
                "bootstrap_precision: N bits in the scheme block, or "
                "precision: N on the call")
        return f"cc->EvalBootstrap({ct}, {iters}, {prec})"

    SEC_MAP = {
        "not_set": "HEStd_NotSet",
        "128-classic": "HEStd_128_classic",
        "128_classic": "HEStd_128_classic",
        "192-classic": "HEStd_192_classic",
        "256-classic": "HEStd_256_classic",
    }

    def _scheme_security_cpp(self) -> str:
        """The OpenFHE security-level enum for the scheme's declared security."""
        sec_val = "128-classic"
        if self.scheme:
            for f in self.scheme.fields:
                if f.key == "security":
                    sec_val = str(f.value)
        return self.SEC_MAP.get(sec_val, "HEStd_128_classic")

    def _fn_has_return(self, fn: ast.FnDecl) -> bool:
        """Check if a function has explicit return statements."""
        if fn.return_type:
            return True
        if fn.body:
            for stmt in fn.body.stmts:
                if isinstance(stmt, ast.ReturnStmt):
                    return True
                if isinstance(stmt, ast.IfStmt):
                    if self._block_has_return(stmt.then_block):
                        return True
        return False

    def _block_has_return(self, block) -> bool:
        if not block:
            return False
        if isinstance(block, ast.Block):
            for stmt in block.stmts:
                if isinstance(stmt, ast.ReturnStmt):
                    return True
        return False

    # ===== Result serialization (io_specs) =====

    def _gen_result_serialization(self, stage: StageInfo):
        """Generate serialization code for the stage's result based on io_specs."""
        writes_specs = [s for s in stage.io_specs
                        if s.kind in ("writes", "writes_plaintext")]
        if not writes_specs:
            self.wl("(void)result;")
            return

        for spec in writes_specs:
            if spec.kind == "writes_plaintext":
                self._gen_serialize_plaintext(stage, spec)
                continue
            for io_type in spec.types:
                type_name = io_type.type_name
                # Find the wire type definition
                wire = self._wire_by_name(type_name)
                if self._is_crypto_params_wire(wire) or base_name(type_name) == "CryptoParams":
                    self._gen_serialize_crypto_params(stage)
                elif io_type.index is not None and wire:
                    # Indexed wire type: IntermediateResult[batch_id]
                    self._gen_serialize_indexed_wire(stage, type_name, wire, io_type.index)
                elif wire:
                    self._gen_serialize_wire(stage, type_name, wire)
                else:
                    # Simple type — serialize directly
                    path_expr = (self._expr_to_cpp(io_type.path_expr)
                                 if io_type.path_expr else self._find_output_dir(stage))
                    fname = base_name(type_name).lower() + ".bin"
                    self.wl(f"Serial::SerializeToFile({path_expr} / \"{fname}\", result, SerType::BINARY);")

    def _gen_serialize_crypto_params(self, stage: StageInfo):
        """Generate serialization for CryptoParams wire type (special OpenFHE handling)."""
        key_dir = self._find_key_dir(stage)
        self.wl("// Serialize CryptoParams to individual files")
        self.wl(f"auto _dir = {key_dir};")
        self.wl("fs::create_directories(_dir);")
        self.wl("auto _cc = result.context;")
        self.wl('Serial::SerializeToFile(_dir / "cc.bin", _cc, SerType::BINARY);')
        self.wl('Serial::SerializeToFile(_dir / "pk.bin", result.public_key, SerType::BINARY);')
        self.wl("// Eval keys require stream-based serialization")
        self.wl('{')
        self.indent()
        self.wl('std::ofstream mk_file(_dir / "mk.bin", std::ios::out | std::ios::binary);')
        self.wl('_cc->SerializeEvalMultKey(mk_file, SerType::BINARY);')
        self.dedent()
        self.wl('}')
        self.wl('{')
        self.indent()
        self.wl('std::ofstream rk_file(_dir / "rk.bin", std::ios::out | std::ios::binary);')
        self.wl('_cc->SerializeEvalAutomorphismKey(rk_file, SerType::BINARY);')
        self.dedent()
        self.wl('}')

    def _gen_serialize_plaintext(self, stage: StageInfo, spec):
        """Generate serialization for writes_plaintext io_spec."""
        if spec.types:
            path_expr = self._expr_to_cpp(spec.types[0].path_expr) if spec.types[0].path_expr else "iodir(inst)"
        else:
            path_expr = "iodir(inst)"
        self.wl(f"// Write plaintext result to disk")
        self.wl(f"auto _out_path = {path_expr};")
        self.wl("fs::create_directories(_out_path.parent_path());")
        self.wl("write2disk(result, _out_path);")

    def _ct_type(self) -> str:
        """The C++ type of a ciphertext value in the current mode."""
        return "std::vector<double>" if self._plain_mode else "Ciphertext<DCRTPoly>"

    def _is_crypto_params_wire(self, wire) -> bool:
        """A wire carrying the crypto context (and keys) — uses the canonical
        cc/pk/mk/rk key-file layout regardless of what the wire is named."""
        if wire is None:
            return False
        return any(isinstance(f.type_ann, ast.NamedType)
                   and f.type_ann.name == "CryptoContext"
                   for f in wire.fields)

    def _field_kind(self, f) -> str:
        """Serialization kind of a wire field: 'enc' | 'vec_enc' | 'mat_enc'
        (vec<vec<enc>>, batch directories) | 'plain'."""
        ann = f.type_ann
        if isinstance(ann, ast.EncType):
            return "enc"
        if isinstance(ann, ast.VecType) and isinstance(ann.elem, ast.EncType):
            return "vec_enc"
        if (isinstance(ann, ast.VecType) and isinstance(ann.elem, ast.VecType)
                and isinstance(ann.elem.elem, ast.EncType)):
            return "mat_enc"
        return "plain"

    def _gen_serialize_wire(self, stage: StageInfo, type_name: str,
                            wire: ast.WireDecl):
        """Serialize a wire by its FIELD TYPES — one predictable layout for
        every wire (no name-based special cases):
          enc<T>            -> {field}.bin
          vec<enc<T>>       -> {field}_<i>.bin
          vec<vec<enc<T>>>  -> batchNNNN/{field}_NNNN.bin
          plain             -> {field}.bin (Serial)
        _gen_load mirrors this exactly."""
        path_expr = self._find_output_dir(stage)
        ext = ".ref.bin" if self._plain_mode else ".bin"
        self.wl(f"// Serialize {type_name} (field-type-driven layout)")
        self.wl(f"auto _dir = {path_expr};")
        self.wl("fs::create_directories(_dir);")

        def _emit_one(target_expr, file_expr):
            if self._plain_mode:
                self.wl(f"nb_plain::write_slots({file_expr}, {target_expr});")
            else:
                self.wl(f"Serial::SerializeToFile({file_expr}, {target_expr}, SerType::BINARY);")

        for f in wire.fields:
            kind = self._field_kind(f)
            if kind == "enc" or kind == "plain":
                _emit_one(f"result.{f.name}", f'_dir / "{f.name}{ext}"')
            elif kind == "vec_enc":
                self.wl(f"for (size_t _i = 0; _i < result.{f.name}.size(); _i++) {{")
                self.indent()
                self.wl(f'auto _fname = _dir / ("{f.name}_" + std::to_string(_i) + "{ext}");')
                _emit_one(f"result.{f.name}[_i]", "_fname")
                self.dedent()
                self.wl("}")
            elif kind == "mat_enc":
                self.wl(f"for (size_t _b = 0; _b < result.{f.name}.size(); _b++) {{")
                self.indent()
                self.wl("std::stringstream _bs; _bs << std::setw(4) << std::setfill('0') << _b;")
                self.wl('auto _bdir = _dir / ("batch" + _bs.str());')
                self.wl("fs::create_directories(_bdir);")
                self.wl(f"for (size_t _i = 0; _i < result.{f.name}[_b].size(); _i++) {{")
                self.indent()
                self.wl("std::stringstream _is; _is << std::setw(4) << std::setfill('0') << _i;")
                _emit_one(f"result.{f.name}[_b][_i]",
                          f'_bdir / ("{f.name}_" + _is.str() + "{ext}")'.replace("{ext}", ext))
                self.dedent()
                self.wl("}")
                self.dedent()
                self.wl("}")

    def _find_output_dir(self, stage: StageInfo) -> str:
        """Find the output directory for a stage's serialized wire output.

        Data-flow aware. A @client stage's wire output is the *upload* the
        server consumes, so it must land in the upload dir (`ctxtupdir`); a
        @server stage's output is the *result* the client consumes, so it
        lands in the download dir (`ctxtdowndir`). Routing every output to
        `ctxtdowndir` (the previous behavior) silently breaks any design that
        declares distinct upload/download dirs: the @client encrypt stage
        wrote the server's input into the download dir while the @server
        stage read it from the upload dir, producing an empty input wire and
        an out-of-bounds crash in the consuming stage (observed as the
        reference twin segfaulting with exit -11).

        Key/context wires never reach here — they use the canonical
        cc/pk/mk/rk layout via `_gen_serialize_crypto_params`. An explicit
        `to:` path on the `writes()` clause also overrides this default
        upstream (see `_gen_serialize_io`). Single-dir designs (only `encdir`)
        are unaffected: the `ctxtupdir` branch is gated on that helper
        existing.
        """
        module, fn_names = self._helper_module(
            stage, "ctxtupdir", "ctxtdowndir", "encdir", "iodir")
        # Client uploads flow "up" to the server; server results flow "down".
        if stage.domain == Domain.CLIENT and "ctxtupdir" in fn_names:
            return f"{fqn(module, 'ctxtupdir')}(inst)"
        if "ctxtdowndir" in fn_names:
            return f"{fqn(module, 'ctxtdowndir')}(inst)"
        if "encdir" in fn_names:
            return f"{fqn(module, 'encdir')}(inst)"
        return f"{fqn(module, 'iodir')}(inst)"

    def _gen_serialize_indexed_wire(self, stage: StageInfo, type_name: str,
                                     wire: ast.WireDecl, index_expr):
        """Generate serialization for indexed wire types like EncryptedResult[batch_id]."""
        idx_cpp = self._expr_to_cpp(index_expr) if isinstance(index_expr, ast.Expr) else str(index_expr)
        out_dir = self._find_output_dir(stage)

        # Determine filename prefix from type name
        # EncryptedResult -> "cipher_result_", IntermediateResult -> intermediate/
        if type_name in ("IntermediateResult",):
            self.wl(f"// Serialize {type_name}[{idx_cpp}] to intermediate directory")
            self.wl(f'auto _idir = {out_dir} / "intermediate";')
            file_pattern = f'std::to_string({idx_cpp}) + ".bin"'
        else:
            self.wl(f"// Serialize {type_name}[{idx_cpp}]")
            self.wl(f"auto _idir = {out_dir};")
            prefix = base_name(type_name).lower().replace("encrypted", "cipher_") + "_"
            file_pattern = f'"{prefix}" + std::to_string({idx_cpp}) + ".bin"'
        self.wl("fs::create_directories(_idir);")
        # For single-field wire types, serialize the field directly
        if len(wire.fields) == 1:
            f = wire.fields[0]
            self.wl(f'Serial::SerializeToFile(_idir / ({file_pattern}), result.{f.name}, SerType::BINARY);')
        else:
            for f in wire.fields:
                self.wl(f'Serial::SerializeToFile(_idir / ({file_pattern.replace(".bin", f"_{f.name}.bin")}), result.{f.name}, SerType::BINARY);')

    # ===== Niobium instrumentation generation =====

    def _gen_niobium_init(self, stage: StageInfo):
        # init(argc, argv) already ran at the top of main (see
        # _gen_main_arg_parsing) so Niobium flags never reach the positional
        # argument parsing.
        # Cooperative (host-driven) auto-tagging: the host owns the
        # init/start/stop/probe/replay/result lifecycle, while input/key/context
        # tagging happens automatically via the instrumented-OpenFHE deserialize
        # hooks (provided by libniobium_client_autofacade). This anchors tagging
        # to deterministic deserialization points so input addresses align with
        # the recorded trace. Must be set before the CryptoContext is loaded.
        self.wl("niobium::compiler().enable_auto_tagging();")
        cache_keys = stage.hardware.get("cache_key", [])
        if cache_keys or self.params:
            self.wl("niobium::Compiler::CacheParameters nb_params;")
            for i, key in enumerate(cache_keys):
                self.wl(f'nb_params.push_back({{"{key}", argv[{i + 1}]}});')
            # a different compile-time parameter is a different circuit: its
            # recording is never replayed for another value
            for p in self.params:
                self.wl(f'nb_params.push_back({{"nbc:{p.name}", {json.dumps(p.text)}}});')
            self.wl("niobium::compiler().cache_parameters(nb_params);")
        self.wl(f'niobium::compiler().set_program_info("{stage.name}", "1.0", '
                f'"Auto-generated from nb DSL");')
        self.wl("niobium::compiler().set_build_info(__FILE__, __LINE__, __TIMESTAMP__);")
        self.blank()

    def _find_key_dir(self, stage: StageInfo) -> str:
        """Extract the key directory from load(CryptoParams, from: ...) or shared functions."""
        stmts = stage.fn.body.stmts if isinstance(stage.fn.body, ast.Block) else []
        for stmt in stmts:
            if isinstance(stmt, ast.LetStmt) and stmt.value and isinstance(stmt.value, ast.CallExpr):
                call = stmt.value
                if isinstance(call.func, ast.Ident) and call.func.name == "load":
                    positional = [a for a in call.args if not a.name]
                    named = {a.name: a.value for a in call.args if a.name}
                    if positional and isinstance(positional[0].value, ast.Ident):
                        loaded = self._wire_by_name(positional[0].value.name)
                        if self._is_crypto_params_wire(loaded) and "from" in named:
                            return self._expr_to_cpp(named["from"])
        # Fallback: check which key directory function exists (main() is
        # outside the namespace, so the helper is qualified).
        module, fn_names = self._helper_module(stage, "pubkeydir", "keydir")
        if "pubkeydir" in fn_names:
            return f"{fqn(module, 'pubkeydir')}(inst)"
        return f"{fqn(module, 'keydir')}(inst)"

    def _gen_key_loading(self, stage: StageInfo):
        key_dir = self._find_key_dir(stage)
        self.wl("// Load crypto context and keys from disk")
        if self._fideslib:
            # The context the client serialized (cc.bin and its .dev sidecar
            # with the rotation indices and bootstrap slots), re-engined for
            # the backend FIDESLIB_BACKEND names; its keys are loaded into
            # OpenFHE's key maps below and uploaded by LoadContext.
            self.wl("CryptoContext<DCRTPoly> _stored_cc;")
            self.wl(f'if (!Serial::DeserializeFromFile({key_dir} / "cc.bin", _stored_cc, SerType::BINARY)) {{')
            self.indent()
            self.wl('throw std::runtime_error("Failed to load CryptoContext");')
            self.dedent()
            self.wl("}")
            self.wl("auto cc = nb_fideslib::import_context(_stored_cc);")
            self.wl("nb_fideslib::set_context(cc);")
        else:
            self.wl("CryptoContext<DCRTPoly> cc;")
            self.wl(f'if (!Serial::DeserializeFromFile({key_dir} / "cc.bin", cc, SerType::BINARY)) {{')
            self.indent()
            self.wl('throw std::runtime_error("Failed to load CryptoContext");')
            self.dedent()
            self.wl("}")
        if "bootstrap" in self.requires:
            # The bootstrap precomputations are not serialized with the
            # context: redo the setup before any EvalBootstrap. The keys
            # themselves arrive in rk.bin. The budget must be the one keygen
            # used; both read the static scheme field through
            # _bootstrap_budget(), and scheme.override(bootstrap_budget: ..)
            # is rejected in _classify_items so they cannot diverge.
            budget = self._bootstrap_budget()
            if self._fideslib:
                # Full-slot bootstrap, the count keygen generated the key for;
                # the engine installs its precomputation for every count in
                # slots_bootstrap at LoadContext.
                self.wl("cc->slots_bootstrap = {cc->GetRingDimension() / 2};")
                self.wl(f"cc->EvalBootstrapSetup(std::vector<uint32_t>{{{budget}, {budget}}}, "
                        "std::vector<uint32_t>{0, 0}, cc->GetRingDimension() / 2);")
            else:
                self.wl(f"cc->EvalBootstrapSetup(std::vector<uint32_t>{{{budget}, {budget}}});")
        self.blank()

        self.wl("PublicKey<DCRTPoly> pk;")
        self.wl(f'if (!Serial::DeserializeFromFile({key_dir} / "pk.bin", pk, SerType::BINARY)) {{')
        self.indent()
        self.wl('throw std::runtime_error("Failed to load PublicKey");')
        self.dedent()
        self.wl("}")
        self.blank()

        # Eval keys — plain OpenFHE deserialization. The FHETCH client captures
        # their polynomial data via tag_keys(cc) below.
        for key_file, key_method, key_type in [
            ("mk.bin", "DeserializeEvalMultKey", "EvalMult"),
            ("rk.bin", "DeserializeEvalAutomorphismKey", "EvalAutomorphism"),
        ]:
            self.wl(f'std::ifstream {key_type.lower()}_file({key_dir} / "{key_file}", '
                    f"std::ios::in | std::ios::binary);")
            self.wl(f"if (!{key_type.lower()}_file.is_open() || "
                    f"!cc->{key_method}({key_type.lower()}_file, SerType::BINARY)) {{")
            self.indent()
            self.wl(f'throw std::runtime_error("Failed to load {key_type} key");')
            self.dedent()
            self.wl("}")
            self.blank()

        # No explicit capture_crypto_context()/tag_keys()/tag_input() here: in
        # cooperative auto-tagging mode the instrumented-OpenFHE deserialize
        # hooks capture the context (on cc.bin load above), tag the eval keys,
        # and tag each input ciphertext as it is deserialized — at deterministic
        # points that keep record/replay addresses aligned.
        if self._fideslib:
            # The engine takes the context, the eval keys (by the public
            # key's tag) and the bootstrap precomputation now.
            self.wl("cc->LoadContext(pk);")
            self.blank()

    def _stage_result_wire(self, stage: StageInfo):
        """Return the wire definition this stage writes (for probe/rehydrate)."""
        for spec in stage.io_specs:
            if spec.kind == "writes":
                for io_type in spec.types:
                    wire = self._wire_by_name(io_type.type_name)
                    if wire:
                        return wire
        return None

    def _gen_result_io(self, stage: StageInfo, action: str):
        """Emit probe() (action='probe') or result() rehydration calls for every
        ciphertext in the stage's result wire. Each ciphertext gets a unique
        probe name so single, vector, and nested (DB) results all round-trip.
        The local wire struct is always named `result`."""
        wire = self._stage_result_wire(stage)
        if wire is None:
            # Unknown shape — treat the whole result as one ciphertext.
            self._emit_ct_io(action, '"result"', "result")
            return

        single_field = len(wire.fields) == 1
        for f in wire.fields:
            ann = f.type_ann
            base = "result" if single_field else f"result_{f.name}"
            if ann and isinstance(ann, ast.EncType):
                self._emit_ct_io(action, f'"{base}"', f"result.{f.name}")
            elif (ann and isinstance(ann, ast.VecType) and ann.elem
                  and isinstance(ann.elem, ast.EncType)):
                if action == "probe":
                    self.wl(f"for (size_t _i = 0; _i < result.{f.name}.size(); ++_i) {{")
                    self.indent()
                    self._emit_ct_io(action,
                                     f'"{base}_" + std::to_string(_i)',
                                     f"result.{f.name}[_i]")
                    self.dedent()
                    self.wl("}")
                else:
                    # Replay branch: the stage body never ran, so result.{f.name}
                    # is an empty vector — a .size()-driven loop would rehydrate
                    # nothing (only scalar fields would round-trip, and the
                    # per-element .bin files would never be written). Grow the
                    # vector by rehydrating result_<field>_<i> until a probe is
                    # absent (result() returns false, printing one benign
                    # "not found" line, at index == count).
                    self.wl(f"for (size_t _i = 0; ; ++_i) {{")
                    self.indent()
                    self.wl("Ciphertext<DCRTPoly> _rehydrated;")
                    self.wl(f'if (!niobium::compiler().result(cc, "{base}_" + std::to_string(_i), _rehydrated)) break;')
                    self.wl(f"result.{f.name}.push_back(_rehydrated);")
                    self.dedent()
                    self.wl("}")
            elif (ann and isinstance(ann, ast.VecType) and ann.elem
                  and isinstance(ann.elem, ast.VecType)
                  and ann.elem.elem and isinstance(ann.elem.elem, ast.EncType)):
                # vec<vec<enc>> — e.g. EncryptedDB rows/payloads
                if action == "probe":
                    self.wl(f"for (size_t _b = 0; _b < result.{f.name}.size(); ++_b)")
                    self.wl(f"for (size_t _i = 0; _i < result.{f.name}[_b].size(); ++_i) {{")
                    self.indent()
                    self._emit_ct_io(action,
                                     f'"{base}_" + std::to_string(_b) + "_" + std::to_string(_i)',
                                     f"result.{f.name}[_b][_i]")
                    self.dedent()
                    self.wl("}")
                else:
                    # Replay branch: grow both dimensions until probes run out
                    # (see the vec<enc> case above for why .size() can't drive it).
                    self.wl(f"for (size_t _b = 0; ; ++_b) {{")
                    self.indent()
                    self.wl("std::vector<Ciphertext<DCRTPoly>> _row;")
                    self.wl(f"for (size_t _i = 0; ; ++_i) {{")
                    self.indent()
                    self.wl("Ciphertext<DCRTPoly> _rehydrated;")
                    self.wl(f'if (!niobium::compiler().result(cc, "{base}_" + std::to_string(_b) + "_" + std::to_string(_i), _rehydrated)) break;')
                    self.wl("_row.push_back(_rehydrated);")
                    self.dedent()
                    self.wl("}")
                    self.wl("if (_row.empty()) break;")
                    self.wl(f"result.{f.name}.push_back(_row);")
                    self.dedent()
                    self.wl("}")

    def _emit_ct_io(self, action: str, name_expr: str, lvalue: str):
        if action == "probe":
            self.wl(f"niobium::compiler().probe({name_expr}, {lvalue});")
        else:
            self.wl(f"if (!niobium::compiler().result(cc, {name_expr}, {lvalue})) {{")
            self.indent()
            self.wl('std::cerr << "[ERROR] Result retrieval failed!" << std::endl;')
            self.wl("return 1;")
            self.dedent()
            self.wl("}")

    # ===== Function generation =====

    def _gen_fn_decl(self, fn: ast.FnDecl, with_cc: bool = False,
                     emit_defaults: bool = False):
        ret = self._fn_return_type(fn)
        params_list = []
        if with_cc:
            params_list.append("CryptoContext<DCRTPoly> cc")
        for p in fn.params:
            decl = f"{self._type_to_cpp(p.type_ann)} {p.name}"
            if emit_defaults and p.default is not None:
                decl += f" = {self._expr_to_cpp(p.default)}"
            params_list.append(decl)
        params = ", ".join(params_list)
        self.w(f"{ret} {fn.name}({params})")

    def _fn_return_type(self, fn: ast.FnDecl) -> str:
        """Determine the C++ return type for a function."""
        if fn.return_type:
            return self._type_to_cpp(fn.return_type)
        # Check if there's a return statement in the body
        if fn.body:
            for stmt in fn.body.stmts:
                if isinstance(stmt, ast.ReturnStmt) and stmt.value:
                    return "auto"
                if isinstance(stmt, ast.IfStmt):
                    if self._block_has_return(stmt.then_block):
                        return "auto"
        return "void"

    def _gen_fn_impl(self, fn: ast.FnDecl, with_cc: bool = False):
        self._gen_fn_decl(fn, with_cc=with_cc)
        self.w(" {\n")
        self.indent()
        # Emit mutable scheme parameters that scheme.override(...) can change,
        # initialized from the scheme declaration so it stays the source of
        # truth (e.g. non-Toy instances keep the declared security level; a Toy
        # branch may override it to not_set).
        if self._fn_has_scheme_override(fn):
            self.wl(f"auto _sec_level = {self._scheme_security_cpp()};")
        if self._fn_depth_override(fn) is not None:
            self.wl(f"auto _nb_depth = {self._scheme_depth()};")
        if fn.body:
            stmts = fn.body.stmts
            # Check for implicit return: if last statement is an ExprStmt
            # and function has a non-void return type, add implicit return
            if stmts and self._fn_return_type(fn) != "void":
                last = stmts[-1]
                if isinstance(last, ast.ExprStmt):
                    # Generate all but last, then add return for last
                    self._gen_stmts_with_record_start(stmts[:-1])
                    val = self._expr_to_cpp(last.expr)
                    self.wl(f"return {val};")
                else:
                    self._gen_stmts_with_record_start(stmts)
            else:
                self._gen_stmts_with_record_start(stmts)
        self.dedent()
        self.wl("}")

    def _gen_stmts_with_record_start(self, stmts):
        """Emit statements. In a @hardware stage, inject the FHETCH recording
        start after the leading input load()s (so their tag_input() calls run
        before start() and the input addresses align with the recorded trace),
        and before the first compute statement."""
        if not getattr(self, "_current_stage_hardware", False):
            for s in stmts:
                self._gen_stmt(s)
            return
        started = False
        for s in stmts:
            if not started and not self._is_input_load_let(s):
                self._emit_hw_record_start()
                started = True
            self._gen_stmt(s)
        if not started:
            # Degenerate: nothing but loads — still need to bracket the trace.
            self._emit_hw_record_start()

    def _is_input_load_let(self, stmt) -> bool:
        """True for `let x = load(...)` or `let x = load(...).field` bindings."""
        if not isinstance(stmt, ast.LetStmt) or stmt.value is None:
            return False
        val = stmt.value
        if isinstance(val, ast.FieldAccess):
            val = val.obj
        return (isinstance(val, ast.CallExpr) and isinstance(val.func, ast.Ident)
                and val.func.name == "load")

    def _emit_hw_record_start(self):
        # Inputs/keys/context are auto-tagged by the deserialize hooks during the
        # load()s above (cooperative mode). Begin recording once all inputs are
        # tagged and before the first compute statement.
        self.wl("if (!niobium::compiler().is_cache_valid()) {")
        self.indent()
        self.wl('std::cout << "[nb] Recording OpenFHE operations" << std::endl;')
        self.wl("niobium::compiler().enable_hollow_mode(_nb_hollow_record);")
        self.wl("niobium::compiler().start();")
        self.dedent()
        self.wl("}")
        self.blank()

    def _gen_block_contents(self, block: ast.Block):
        # A `let` declared inside this block is out of scope once it ends: a
        # sibling block's `let` of the same name must declare again, not
        # assign. Restore the declared set on exit.
        saved = set(self._declared_vars)
        try:
            for stmt in block.stmts:
                self._gen_stmt(stmt)
        finally:
            # Names first declared inside the block go out of scope with it:
            # forget their encrypted-ness too, so no stale entry survives.
            # Names declared before the block keep whatever the block assigned.
            for name in self._declared_vars - saved:
                self._enc_vars.discard(name)
                self._plain_vars.discard(name)
            self._declared_vars = saved

    # ===== Statement generation =====

    def _gen_stmt(self, stmt: ast.Node):
        if isinstance(stmt, ast.LetStmt):
            self._gen_let_stmt(stmt)

        elif isinstance(stmt, ast.AssignStmt):
            target = self._expr_to_cpp(stmt.target)
            value = self._expr_to_cpp(stmt.value)
            self.wl(f"{target} = {value};")

        elif isinstance(stmt, ast.ReturnStmt):
            if stmt.value:
                self._in_return_expr = True
                val = self._expr_to_cpp(stmt.value)
                self._in_return_expr = False
                self.wl(f"return {val};")
            else:
                self.wl("return;")

        elif isinstance(stmt, ast.AssertStmt):
            cond = self._expr_to_cpp(stmt.condition)
            if stmt.message:
                self.wl(f'if (!({cond})) {{ throw std::runtime_error("{stmt.message}"); }}')
            else:
                self.wl(f"assert({cond});")

        elif isinstance(stmt, ast.IfStmt):
            self._gen_if_stmt(stmt)

        elif isinstance(stmt, ast.ForStmt):
            self._gen_for(stmt)

        elif isinstance(stmt, ast.MatchStmt):
            self._gen_match(stmt)

        elif isinstance(stmt, ast.ExprStmt):
            val = self._expr_to_cpp(stmt.expr)
            self.wl(f"{val};")

    def _gen_let_stmt(self, stmt: ast.LetStmt):
        # Track provable encrypted/plaintext state for this binding so later
        # uses don't depend on the variable's name (see _is_encrypted_expr).
        self._record_let_enc_state(stmt)
        if stmt.type_ann:
            cpp_type = self._type_to_cpp(stmt.type_ann)
        else:
            cpp_type = "auto"

        if stmt.value:
            # Handle for-expression assigned to a let
            if isinstance(stmt.value, ast.ForExpr):
                self._gen_for_expr_as_stmt(stmt.name, cpp_type, stmt.value)
                return
            # Handle if-expression assigned to a let (destructuring)
            if isinstance(stmt.value, ast.IfExpr):
                self._current_tuple_names = stmt.tuple_names
                self._gen_if_expr_as_stmt(stmt.name, cpp_type, stmt.value)
                self._current_tuple_names = None
                return
            val = self._expr_to_cpp(stmt.value)
            # Track keygen result variables for field access mapping
            if (isinstance(stmt.value, ast.CallExpr) and
                isinstance(stmt.value.func, ast.Ident) and
                stmt.value.func.name == "keygen"):
                self._keygen_vars.add(stmt.name)
            # Handle zero() initialization — use nullptr for Ciphertext
            if isinstance(stmt.value, ast.CallExpr) and isinstance(stmt.value.func, ast.Ident):
                if stmt.value.func.name == "zero":
                    if cpp_type == "Ciphertext<DCRTPoly>":
                        self.wl(f"{cpp_type} {stmt.name};  // initialized to null")
                        return
            # Destructured binding: let (a, b) = expr → auto [a, b] = expr
            if stmt.tuple_names and len(stmt.tuple_names) > 1:
                names = ", ".join(stmt.tuple_names)
                self.wl(f"auto [{names}] = {val};")
                return
            # Track local variable types for later use (e.g. in ArrayLiteral inference)
            inferred_type = self._infer_expr_cpp_type(stmt.value)
            if stmt.type_ann and not self._has_enc_type(stmt.type_ann):
                inferred_type = cpp_type
            if inferred_type:
                self._local_var_cpp_types[stmt.name] = inferred_type
            # Let-rebinding: if variable already declared in this scope, use assignment
            if stmt.name in self._declared_vars:
                self.wl(f"{stmt.name} = {val};")
            else:
                self._declared_vars.add(stmt.name)
                self.wl(f"{cpp_type} {stmt.name} = {val};")
        else:
            self.wl(f"{cpp_type} {stmt.name};")


    def _const_bool(self, expr) -> bool | None:
        """The value of a condition that depends on build parameters only:
        `const` names (with their --set values) compared with literals, or
        combined with && || !. None when the condition is not constant. A
        branch the parameters rule out is not generated at all, so what it
        contains (a save() on a stage-local path, say) is not held to the
        rules of the stages that do run: `if MODE == 2 { save(...) }` in a
        build with MODE=1 is dead code, not a probe."""
        def value(e):
            if isinstance(e, ast.IntLiteral):
                return e.value
            if isinstance(e, ast.BoolLiteral):
                return e.value
            if isinstance(e, ast.Ident):
                # a const is referred to by its name, or module-qualified
                # (`mod::NAME`) once the resolver has been over it
                for c in self.consts:
                    names = {c.name, f"{getattr(c, 'module', '')}::{c.name}"}
                    if e.name in names and isinstance(c.value, (ast.IntLiteral, ast.BoolLiteral)):
                        return c.value.value
                return None
            if isinstance(e, ast.UnaryExpr) and e.op == "!":
                v = value(e.operand)
                return None if v is None else not v
            if isinstance(e, ast.BinaryExpr):
                if e.op in ("&&", "||"):
                    l, r = value(e.left), value(e.right)
                    if l is None or r is None:
                        return None
                    return (l and r) if e.op == "&&" else (l or r)
                l, r = value(e.left), value(e.right)
                if l is None or r is None or isinstance(l, bool) != isinstance(r, bool):
                    return None
                ops = {"==": l == r, "!=": l != r, "<": l < r, "<=": l <= r, ">": l > r, ">=": l >= r}
                return ops.get(e.op)
            return None
        v = value(expr)
        return None if v is None else bool(v)

    def _gen_if_stmt(self, stmt: ast.IfStmt):
        folded = self._const_bool(stmt.condition)
        if folded is True:
            self._gen_block_contents(stmt.then_block)
            return
        if folded is False:
            if isinstance(stmt.else_block, ast.IfStmt):
                self._gen_if_stmt(stmt.else_block)
            elif stmt.else_block:
                self._gen_block_contents(stmt.else_block)
            return
        cond = self._expr_to_cpp(stmt.condition)
        self.wl(f"if ({cond}) {{")
        self.indent()
        self._gen_block_contents(stmt.then_block)
        self.dedent()
        if stmt.else_block:
            if isinstance(stmt.else_block, ast.IfStmt):
                self.w("  " * self.indent_level + "} else ")
                self._gen_if_chain(stmt.else_block)
            else:
                self.wl("} else {")
                self.indent()
                self._gen_block_contents(stmt.else_block)
                self.dedent()
                self.wl("}")
        else:
            self.wl("}")

    def _gen_if_chain(self, stmt: ast.IfStmt):
        cond = self._expr_to_cpp(stmt.condition)
        self.w(f"if ({cond}) {{\n")
        self.indent()
        self._gen_block_contents(stmt.then_block)
        self.dedent()
        if stmt.else_block:
            if isinstance(stmt.else_block, ast.IfStmt):
                self.w("  " * self.indent_level + "} else ")
                self._gen_if_chain(stmt.else_block)
            else:
                self.wl("} else {")
                self.indent()
                self._gen_block_contents(stmt.else_block)
                self.dedent()
                self.wl("}")
        else:
            self.wl("}")

    def _loop_binding_states(self, names, iterable):
        """Encrypted-ness of loop-bound variables, derived from the iterable.
        Iterating an encrypted collection yields encrypted elements; ranges
        yield plain indices; replicate()/enumerate() yield (plain, element)."""
        rng = iterable
        if isinstance(rng, ast.MethodCall) and rng.method == "rev":
            rng = rng.obj
        if len(names) == 1:
            if isinstance(rng, ast.RangeExpr):
                return {names[0]: False}
            return {names[0]: self._struct_enc_state(iterable)}
        if len(names) == 2:
            idx, val = names
            if isinstance(iterable, ast.MethodCall) and iterable.method == "replicate":
                # slot replicator yields (index, replicated ciphertext)
                return {idx: False, val: True}
            if (isinstance(iterable, ast.CallExpr)
                    and isinstance(iterable.func, ast.Ident)
                    and iterable.func.name == "enumerate" and iterable.args):
                return {idx: False,
                        val: self._struct_enc_state(iterable.args[0].value)}
            return {idx: False, val: None}
        return {n: None for n in names}

    def _push_loop_bindings(self, names, iterable):
        return self._push_named_bindings(
            self._loop_binding_states(list(names), iterable))

    def _push_named_bindings(self, states):
        saved = []
        for name, st in states.items():
            saved.append((name, name in self._enc_vars, name in self._plain_vars))
            self._enc_vars.discard(name)
            self._plain_vars.discard(name)
            if st is True:
                self._enc_vars.add(name)
            elif st is False:
                self._plain_vars.add(name)
        return saved

    def _pop_loop_bindings(self, saved):
        for name, was_enc, was_plain in saved:
            self._enc_vars.discard(name)
            self._plain_vars.discard(name)
            if was_enc:
                self._enc_vars.add(name)
            if was_plain:
                self._plain_vars.add(name)

    def _gen_for(self, stmt: ast.ForStmt):
        saved = self._push_loop_bindings(stmt.pattern.names, stmt.iterable)
        it = stmt.iterable
        if len(stmt.pattern.names) == 1 and isinstance(it, ast.RangeExpr):
            self._loop_frames.append({
                "var": stmt.pattern.names[0], "range": True,
                "start": self._expr_to_cpp(it.start), "end": self._expr_to_cpp(it.end),
                "op": "<=" if it.inclusive else "<",
                "start_ast": it.start, "end_ast": it.end})
        else:
            self._loop_frames.append({"vars": list(stmt.pattern.names), "range": False})
        try:
            self._gen_for_impl(stmt)
        finally:
            self._loop_frames.pop()
            self._pop_loop_bindings(saved)

    def _gen_for_impl(self, stmt: ast.ForStmt):
        if len(stmt.pattern.names) == 1:
            var = stmt.pattern.names[0]
            if isinstance(stmt.iterable, ast.RangeExpr):
                start = self._expr_to_cpp(stmt.iterable.start)
                end = self._expr_to_cpp(stmt.iterable.end)
                op = "<=" if stmt.iterable.inclusive else "<"
                self.wl(f"for (auto {var} = {start}; {var} {op} {end}; {var}++) {{")
            elif isinstance(stmt.iterable, ast.MethodCall) and stmt.iterable.method == "rev":
                # Handle (0..n).rev() — reverse range
                inner = stmt.iterable.obj
                if isinstance(inner, ast.RangeExpr):
                    start = self._expr_to_cpp(inner.start)
                    end = self._expr_to_cpp(inner.end)
                    self.wl(f"for (int {var} = {end} - 1; {var} >= {start}; {var}--) {{")
                else:
                    iterable = self._expr_to_cpp(stmt.iterable)
                    self.wl(f"for (auto& {var} : {iterable}) {{")
            else:
                iterable = self._expr_to_cpp(stmt.iterable)
                self.wl(f"for (auto& {var} : {iterable}) {{")
        else:
            idx, val = stmt.pattern.names
            if isinstance(stmt.iterable, ast.MethodCall) and stmt.iterable.method == "replicate":
                # Special case for slot replicator iteration
                obj = self._expr_to_cpp(stmt.iterable.obj)
                args = [self._expr_to_cpp(a.value) for a in stmt.iterable.args]
                self.wl(f"{{ size_t {idx} = 0;")
                self.wl(f"for (auto {val} = {obj}.init({', '.join(args)}); "
                        f"{val} != nullptr; "
                        f"{val} = {obj}.next_replica(), {idx}++) {{")
            elif isinstance(stmt.iterable, ast.CallExpr) and isinstance(stmt.iterable.func, ast.Ident) and stmt.iterable.func.name == "enumerate":
                # enumerate(collection) → index + value iteration
                inner_args = [self._expr_to_cpp(a.value) for a in stmt.iterable.args]
                collection = inner_args[0] if inner_args else "collection"
                self.wl(f"{{ size_t {idx} = 0;")
                self.wl(f"for (auto& {val} : {collection}) {{")
            else:
                iterable = self._expr_to_cpp(stmt.iterable)
                self.wl(f"{{ size_t {idx} = 0;")
                self.wl(f"for (auto& {val} : {iterable}) {{")

        self.indent()
        self._gen_block_contents(stmt.body)
        if len(stmt.pattern.names) == 2:
            if not (isinstance(stmt.iterable, ast.MethodCall) and stmt.iterable.method == "replicate"):
                # The index advances with the element, inside the loop body
                # (the replicator loop increments it in its for-header).
                idx = stmt.pattern.names[0]
                self.wl(f"{idx}++;")
        self.dedent()
        self.wl("}")

        if len(stmt.pattern.names) == 2:
            self.wl("}")

    @staticmethod
    def _is_wildcard(pattern) -> bool:
        """The catch-all arm `_`: the parser's WildcardPattern (an
        IdentPattern named `_` is accepted too)."""
        return isinstance(pattern, ast.WildcardPattern) or (
            isinstance(pattern, ast.IdentPattern) and pattern.name == "_")

    def _gen_match(self, stmt: ast.MatchStmt):
        subject = self._expr_to_cpp(stmt.subject)
        self.wl(f"switch ({subject}) {{")
        self.indent()
        for arm in stmt.arms:
            if self._is_wildcard(arm.pattern):
                self.wl("default: {")
            elif isinstance(arm.pattern, ast.IdentPattern):
                self.wl(f"case {arm.pattern.name}: {{")
            elif isinstance(arm.pattern, ast.LiteralPattern):
                val = self._expr_to_cpp(arm.pattern.value)
                self.wl(f"case {val}: {{")
            else:
                self.wl(f"/* unhandled pattern */ {{")

            self.indent()
            if isinstance(arm.body, ast.Block):
                # For multi-statement blocks, emit all but last stmt normally,
                # then emit the last ExprStmt as a return
                stmts = arm.body.stmts
                if stmts:
                    for s in stmts[:-1]:
                        self._gen_stmt(s)
                    last = stmts[-1]
                    if isinstance(last, ast.ExprStmt):
                        val = self._expr_to_cpp(last.expr)
                        self.wl(f"return {val};")
                    elif isinstance(last, ast.ReturnStmt):
                        self._gen_stmt(last)
                    else:
                        self._gen_stmt(last)
            elif isinstance(arm.body, ast.ReturnStmt):
                self._gen_stmt(arm.body)
            else:
                val = self._expr_to_cpp(arm.body)
                self.wl(f"return {val};")
            self.wl("break;")
            self.dedent()
            self.wl("}")
        # Add default: __builtin_unreachable() if no default arm was generated
        has_default = any(self._is_wildcard(arm.pattern) for arm in stmt.arms)
        if not has_default:
            self.wl("default: __builtin_unreachable();")
        self.dedent()
        self.wl("}")

    # ===== For-expression codegen (vector comprehension) =====

    def _gen_for_expr_as_stmt(self, name: str, cpp_type: str, expr: ast.ForExpr):
        saved = self._push_loop_bindings(expr.pattern.names, expr.iterable)
        try:
            self._gen_for_expr_as_stmt_impl(name, cpp_type, expr)
        finally:
            self._pop_loop_bindings(saved)

    def _gen_for_expr_as_stmt_impl(self, name: str, cpp_type: str, expr: ast.ForExpr):
        """Generate a for-expression as a statement block producing a vector."""
        if len(expr.pattern.names) == 1:
            var = expr.pattern.names[0]
        else:
            var = expr.pattern.names[0]

        # Determine the loop body's last expression
        body_stmts = expr.body.stmts if expr.body else []

        if isinstance(expr.iterable, ast.RangeExpr):
            start = self._expr_to_cpp(expr.iterable.start)
            end = self._expr_to_cpp(expr.iterable.end)
            op = "<=" if expr.iterable.inclusive else "<"

            # Figure out the accumulation pattern from body
            if body_stmts:
                last = body_stmts[-1]
                # Simple transform: each iteration produces a value to collect
                if isinstance(last, ast.ExprStmt) or isinstance(last, ast.Expr):
                    # Determine element type — prefer explicit cast type to avoid
                    # decltype referencing the loop variable before it's in scope
                    last_ast = last.expr if isinstance(last, ast.ExprStmt) else last
                    elem_type = None
                    if isinstance(last_ast, ast.CastExpr) and last_ast.target_type:
                        elem_type = self._type_to_cpp(last_ast.target_type)
                    elif self._is_encrypted_expr(last_ast):
                        elem_type = self._ct_type()
                    if elem_type:
                        self.wl(f"std::vector<{elem_type}> {name};")
                    else:
                        self.wl(f"std::vector<decltype({self._expr_to_cpp(last_ast)})> {name};")
                    self.wl(f"for (auto {var} = {start}; {var} {op} {end}; {var}++) {{")
                    self.indent()
                    for s in body_stmts[:-1]:
                        self._gen_stmt(s)
                    last_expr = last.expr if isinstance(last, ast.ExprStmt) else last
                    val = self._expr_to_cpp(last_expr)
                    self.wl(f"{name}.push_back({val});")
                    self.dedent()
                    self.wl("}")
                    return

            # Fallback: generate as loop with auto type
            self.wl(f"{cpp_type} {name};")
            self.wl(f"for (auto {var} = {start}; {var} {op} {end}; {var}++) {{")
            self.indent()
            for s in body_stmts:
                self._gen_stmt(s)
            self.dedent()
            self.wl("}")
        else:
            iterable = self._expr_to_cpp(expr.iterable)
            # Transform loop: apply body to each element, collect results
            # Determine element type for vector declaration
            effective_type = cpp_type
            if effective_type == "auto" and body_stmts:
                last = body_stmts[-1]
                if isinstance(last, ast.ExprStmt):
                    if self._is_encrypted_expr(last.expr):
                        effective_type = f"std::vector<{self._ct_type()}>"
                    else:
                        effective_type = "std::vector<decltype(0)>"
            # Also detect nested ForStmt as collecting expression
            if effective_type == "auto" and body_stmts:
                last = body_stmts[-1]
                if isinstance(last, ast.ForStmt):
                    effective_type = f"std::vector<std::vector<{self._ct_type()}>>"
            self.wl(f"{effective_type} {name};")
            self.wl(f"for (auto& {var} : {iterable}) {{")
            self.indent()
            if body_stmts:
                for s in body_stmts[:-1]:
                    self._gen_stmt(s)
                last = body_stmts[-1]
                if isinstance(last, ast.ExprStmt):
                    val = self._expr_to_cpp(last.expr)
                    self.wl(f"{name}.push_back({val});")
                elif isinstance(last, ast.ForStmt):
                    # Nested for collecting results — convert to inline IIFE
                    inner_for_expr = ast.ForExpr(
                        loc=last.loc, pattern=last.pattern,
                        iterable=last.iterable, body=last.body)
                    val = self._gen_for_expr_inline(inner_for_expr)
                    self.wl(f"{name}.push_back({val});")
                else:
                    self._gen_stmt(last)
            self.dedent()
            self.wl("}")

    # ===== If-expression codegen =====

    def _gen_if_expr_as_stmt(self, name: str, cpp_type: str, expr: ast.IfExpr):
        """Generate an if-expression as a statement with branches."""
        cond = self._expr_to_cpp(expr.condition)

        # Try to extract simple values from then/else blocks
        then_val = self._block_result_expr(expr.then_block)
        else_val = self._block_result_expr(expr.else_block) if expr.else_block else None

        if then_val and else_val:
            then_cpp = self._expr_to_cpp(then_val)
            else_cpp = self._expr_to_cpp(else_val)
            # Check if these are tuple-like (array literals for destructuring)
            # Get the original tuple names from the LetStmt if available
            tuple_names = getattr(self, '_current_tuple_names', None)
            if isinstance(then_val, ast.ArrayLiteral) and tuple_names:
                parts = tuple_names
                self.wl(f"// Destructured if-expression")
                for i, p in enumerate(parts):
                    tv = self._expr_to_cpp(then_val.elements[i]) if i < len(then_val.elements) else "0"
                    ev = self._expr_to_cpp(else_val.elements[i]) if isinstance(else_val, ast.ArrayLiteral) and i < len(else_val.elements) else "0"
                    self.wl(f"auto {p} = ({cond}) ? {tv} : {ev};")
            else:
                self.wl(f"auto {name} = ({cond}) ? {then_cpp} : {else_cpp};")
        else:
            # Full block if-expression
            self.wl(f"{cpp_type} {name};")
            self.wl(f"if ({cond}) {{")
            self.indent()
            if expr.then_block:
                self._gen_block_contents(expr.then_block)
            self.dedent()
            if expr.else_block:
                self.wl("} else {")
                self.indent()
                if isinstance(expr.else_block, ast.Block):
                    self._gen_block_contents(expr.else_block)
                self.dedent()
            self.wl("}")

    def _block_result_expr(self, block) -> ast.Expr | None:
        """Extract the result expression from a block (last stmt if it's an ExprStmt)."""
        if isinstance(block, ast.Block) and block.stmts:
            last = block.stmts[-1]
            if isinstance(last, ast.ExprStmt):
                return last.expr
        if isinstance(block, ast.Expr):
            return block
        return None

    # ===== Expression generation =====

    def _expr_to_cpp(self, expr: ast.Expr | None) -> str:
        if expr is None:
            return ""

        if isinstance(expr, ast.IntLiteral):
            return str(expr.value)

        if isinstance(expr, ast.FloatLiteral):
            return str(expr.value)

        if isinstance(expr, ast.StringLiteral):
            return f'"{expr.value}"'

        if isinstance(expr, ast.BoolLiteral):
            return "true" if expr.value else "false"

        if isinstance(expr, ast.Ident):
            # Map operator-as-value identifiers
            if expr.name == "op_+":
                return "std::plus<>()"
            if expr.name == "op_*":
                return "std::multiplies<>()"
            return expr.name

        if isinstance(expr, ast.BinaryExpr):
            return self._gen_binary_expr(expr)

        if isinstance(expr, ast.UnaryExpr):
            operand = self._expr_to_cpp(expr.operand)
            if expr.op == "-":
                if self._is_encrypted_expr(expr.operand):
                    return f"cc->EvalNegate({operand})"
                return f"(-{operand})"
            return f"(!{operand})"

        if isinstance(expr, ast.CastExpr):
            inner = self._expr_to_cpp(expr.expr)
            target = self._type_to_cpp(expr.target_type)
            return f"static_cast<{target}>({inner})"

        if isinstance(expr, ast.PipeExpr):
            return self._gen_pipe_expr(expr)

        if isinstance(expr, ast.CallExpr):
            return self._gen_call_expr(expr)

        if isinstance(expr, ast.FieldAccess):
            obj = self._expr_to_cpp(expr.obj)
            field = expr.field_name
            # Map keygen result fields (KeyPair<DCRTPoly>)
            if isinstance(expr.obj, ast.Ident) and expr.obj.name in self._keygen_vars:
                kp_map = {
                    "context": ("nb_fideslib::context()" if self._fideslib
                                else f"{obj}.publicKey->GetCryptoContext()"),
                    "public": f"{obj}.publicKey",
                    "public_key": f"{obj}.publicKey",
                    "secret": f"{obj}.secretKey",
                    # Eval keys are stored in the CryptoContext, not on the KeyPair
                    # They get serialized separately via stream APIs
                    "eval_mult": "nullptr /* eval keys in cc */",
                    "eval_rot": "nullptr /* eval keys in cc */",
                }
                if field in kp_map:
                    return kp_map[field]
            # Map DSL field names that conflict with C++ keywords
            if field == "public":
                field = "public_key"
            return f"{obj}.{field}"

        if isinstance(expr, ast.MethodCall):
            return self._gen_method_call(expr)

        if isinstance(expr, ast.IndexExpr):
            # Detect 2D slice: matrix[i..j, col] → extract column col from rows i..j
            if isinstance(expr.obj, ast.SliceExpr):
                mat = self._expr_to_cpp(expr.obj.obj)
                start = self._expr_to_cpp(expr.obj.start)
                end = self._expr_to_cpp(expr.obj.end)
                col = self._expr_to_cpp(expr.index)
                return (f"[&]() {{ auto& _m = {mat}; "
                        f"std::remove_reference_t<decltype(_m[0])> _col; "
                        f"for (auto _k = {start}; _k < {end}; _k++) "
                        f"_col.push_back(_m[_k][{col}]); return _col; }}()")
            obj = self._expr_to_cpp(expr.obj)
            idx = self._expr_to_cpp(expr.index)
            return f"{obj}[{idx}]"

        if isinstance(expr, ast.SliceExpr):
            obj = self._expr_to_cpp(expr.obj)
            start = self._expr_to_cpp(expr.start)
            end = self._expr_to_cpp(expr.end)
            return (f"std::vector<decltype({obj})::value_type>"
                    f"({obj}.begin() + {start}, {obj}.begin() + {end})")

        if isinstance(expr, ast.ArrayLiteral):
            elems = [self._expr_to_cpp(e) for e in expr.elements]
            # Check if this is a tuple expression (parsed from parenthesized comma-separated values)
            # If the current function has a TupleType return, generate std::make_pair/tuple
            # Only do this when we are actually in a return expression context
            if (self._in_return_expr
                    and self._current_fn and isinstance(self._current_fn.return_type, ast.TupleType)
                    and len(expr.elements) == len(self._current_fn.return_type.elements)):
                if len(elems) == 2:
                    return f"std::make_pair({elems[0]}, {elems[1]})"
                return f"std::make_tuple({', '.join(elems)})"
            # Detect nested array literals that need explicit vector types
            # (bare brace-init-lists can't be deduced by auto or returned)
            has_inner_array = any(isinstance(e, ast.ArrayLiteral) for e in expr.elements)
            if has_inner_array:
                # Infer inner element type from the first inner array's elements
                inner = expr.elements[0]
                if isinstance(inner, ast.ArrayLiteral) and inner.elements:
                    first_elem = inner.elements[0]
                    if isinstance(first_elem, ast.CastExpr) and first_elem.target_type:
                        inner_type = self._type_to_cpp(first_elem.target_type)
                    elif isinstance(first_elem, ast.Ident) and first_elem.name in self._local_var_cpp_types:
                        inner_type = self._local_var_cpp_types[first_elem.name]
                    elif isinstance(first_elem, ast.IntLiteral):
                        inner_type = "int64_t"
                    else:
                        inner_type = "double"
                    inner_strs = [self._expr_to_cpp(e) for e in expr.elements]
                    return (f"std::vector<std::vector<{inner_type}>>"
                            "{" + ", ".join(inner_strs) + "}")
            return "{" + ", ".join(elems) + "}"

        if isinstance(expr, ast.StructLiteral):
            # Skip fields that were excluded from the C++ struct definition
            SKIP_WIRE_FIELDS = {
                "CryptoParams": {"eval_mult_key", "eval_rot_keys"},
            }
            skip = SKIP_WIRE_FIELDS.get(base_name(expr.type_name), set())
            # Find wire definition for enc field detection
            wire_def = self._wire_by_name(expr.type_name)
            enc_fields = set()
            if wire_def:
                for wf in wire_def.fields:
                    if isinstance(wf.type_ann, ast.EncType):
                        enc_fields.add(wf.name)
            fields = []
            for fi in expr.fields:
                if fi.name in skip:
                    continue
                val = self._expr_to_cpp(fi.value) if fi.value else fi.name
                # Cast ConstCiphertext to Ciphertext for enc wire fields
                if fi.name in enc_fields and not self._plain_mode:
                    val = f"std::const_pointer_cast<CiphertextImpl<DCRTPoly>>({val})"
                fields.append(f".{fi.name} = {val}")
            return f"{expr.type_name}{{{', '.join(fields)}}}"

        if isinstance(expr, ast.Closure):
            return self._gen_closure(expr)

        if isinstance(expr, ast.ForExpr):
            return self._gen_for_expr_inline(expr)

        if isinstance(expr, ast.IfExpr):
            return self._gen_if_expr_inline(expr)

        if isinstance(expr, ast.MatchExpr):
            return self._gen_match_expr_inline(expr)

        if isinstance(expr, ast.RangeExpr):
            # Ranges used inline (not in for loops) - shouldn't normally happen
            start = self._expr_to_cpp(expr.start)
            end = self._expr_to_cpp(expr.end)
            return f"/* range {start}..{end} */"

        return f"/* unknown expr: {type(expr).__name__} */"

    def _gen_binary_expr(self, expr: ast.BinaryExpr) -> str:
        left = self._expr_to_cpp(expr.left)
        right = self._expr_to_cpp(expr.right)

        # FHE-aware operator mapping: only when at least one operand is encrypted
        left_enc = self._is_encrypted_expr(expr.left)
        right_enc = self._is_encrypted_expr(expr.right)
        either_enc = left_enc or right_enc

        if either_enc:
            # When mixing ciphertext with plaintext vector, wrap vector in plaintext
            def _maybe_wrap_plaintext(cpp_str, is_enc, ast_expr):
                if is_enc:
                    return cpp_str
                # Check if the expression is likely a vector (function returning vector, etc.)
                if self._is_vector_expr(ast_expr):
                    return f"cc->MakeCKKSPackedPlaintext({cpp_str})"
                return cpp_str
            if self._plain_mode:
                # Cleartext twin: elementwise slot-vector arithmetic. The
                # vector/scalar distinction is handled by overloads.
                if expr.op == "+":
                    if left_enc and right_enc:
                        return f"nb_plain::nullsafe_add({left}, {right})"
                    return f"nb_plain::add({left}, {right})"
                if expr.op == "-":
                    return f"nb_plain::sub({left}, {right})"
                if expr.op in ("*", "*_norelin"):
                    return f"nb_plain::mul({left}, {right})"
            # A plaintext vector operand is encoded AT THE CIPHERTEXT'S LEVEL,
            # with the ciphertext bound once. OpenFHE would otherwise encode
            # it at level 0 (every tower) and drop the towers the product does
            # not use; the recorded FHETCH trace tags the plaintext as made,
            # so a full-depth encoding costs the trace one plaintext of
            # (total towers) x (ring) per product. A matrix-vector circuit
            # is thousands of such products: megabytes of trace per
            # diagonal at full depth, kilobytes at the ciphertext's level.
            if left_enc != right_enc and expr.op in ("+", "-", "*"):
                vec_left = not left_enc and self._is_vector_expr(expr.left)
                vec_right = not right_enc and self._is_vector_expr(expr.right)
                if vec_left or vec_right:
                    ct, vec = (right, left) if vec_left else (left, right)
                    pt = (f"cc->MakeCKKSPackedPlaintext(_v, 1, _ct->GetLevel(), "
                          f"nullptr, _ct->GetSlots())")
                    if expr.op == "+":
                        call = f"cc->{FHE_ADD}(_ct, _pt)"
                    elif expr.op == "-":
                        call = (f"cc->{FHE_SUB}(_pt, _ct)" if vec_left
                                else f"cc->{FHE_SUB}(_ct, _pt)")
                    else:
                        call = f"cc->{FHE_MUL}(_ct, _pt)"
                    # nb_recipe::plaintext: the hook sees every such plaintext
                    return (f"[&]() {{ auto _ct = {ct}; const std::vector<double>& _v = {vec}; auto _pt = {pt}; "
                            f"nb_recipe::plaintext(&_pt, _v); return {call}; }}()")
            l = _maybe_wrap_plaintext(left, left_enc, expr.left)
            r = _maybe_wrap_plaintext(right, right_enc, expr.right)
            # OpenFHE's EvalAdd/EvalSub(ct, Plaintext&) take a NON-const
            # lvalue reference; a freshly wrapped MakeCKKSPackedPlaintext
            # rvalue can't bind (EvalMult takes ConstPlaintext&, which can).
            # Materialize the plaintext operand in an IIFE local.
            # The instrumented OpenFHE declares both
            #   EvalAdd(ConstCiphertext<Element>&, Plaintext&)
            #   EvalSub(ConstCiphertext<Element>&, Plaintext&)
            # with an lvalue Plaintext&, so a MakeCKKSPackedPlaintext(...)
            # temporary cannot bind directly to either: bind it to a local
            # first. (EvalMult takes a ConstPlaintext& and needs no wrapper.)
            def _with_pt(fn_name, a, b, b_wrapped):
                if b_wrapped:
                    return (f"[&]() {{ auto _pt = {b}; "
                            f"return cc->{fn_name}({a}, _pt); }}()")
                return f"cc->{fn_name}({a}, {b})"
            if expr.op == "+":
                # Use NullSafeEvalAdd only when both are ciphertexts;
                # for enc + scalar, use cc->EvalAdd directly
                if left_enc and right_enc:
                    return f"NullSafeEvalAdd(cc, {l}, {r})"
                if l != left and not left_enc:
                    return _with_pt(FHE_ADD, r, l, True)  # pt + ct commutes
                return _with_pt(FHE_ADD, l, r, r != right and not right_enc)
            if expr.op == "-":
                return _with_pt(FHE_SUB, l, r, r != right and not right_enc)
            if expr.op == "*":
                return f"cc->{FHE_MUL}({l}, {r})"
            if expr.op == "*_norelin":
                return f"cc->{FHE_MUL_NORELIN}({l}, {r})"

        # Plain *_norelin still maps to the FHE call
        if expr.op == "*_norelin":
            return f"cc->{FHE_MUL_NORELIN}({left}, {right})"

        if expr.op == "^":
            return f"std::pow({left}, {right})"
        if expr.op == "/":
            return f"({left} / {right})"

        cpp_op = CPP_OP_MAP.get(expr.op, expr.op)
        return f"({left} {cpp_op} {right})"

    def _gen_pipe_expr(self, expr: ast.PipeExpr) -> str:
        left = self._expr_to_cpp(expr.left)
        if isinstance(expr.right, ast.CallExpr):
            func = self._expr_to_cpp(expr.right.func)
            args = [left] + [self._expr_to_cpp(a.value) for a in expr.right.args]

            # Map piped DSL functions to C++ equivalents
            if isinstance(expr.right.func, ast.Ident):
                fname = expr.right.func.name
                if fname == "transpose":
                    return f"transpose_matrix({left})"
                if fname == "batch":
                    return f"batch_rows({left}, {args[1]})"
                if fname == "scale":
                    return f"scale_batched({left}, {args[1]})"
                if fname == "slot_sum":
                    if self._plain_mode:
                        return f"nb_plain::slot_sum({left}, {args[1]})"
                    if self._fideslib:
                        self._fideslib_unsupported("slot_sum (EvalSum)")
                    return f"cc->EvalSum({left}, {args[1]})"

            return f"{func}({', '.join(args)})"
        # Bare Ident on the right side of pipe (e.g., x |> transpose)
        if isinstance(expr.right, ast.Ident):
            fname = expr.right.name
            if fname == "transpose":
                return f"transpose_matrix({left})"
            if fname == "relin":
                if self._plain_mode:
                    return f"({left})"
                return (f"[&]() {{ auto tmp = {left}; "
                        f"cc->RelinearizeInPlace(tmp); return tmp; }}()")
            return f"{fname}({left})"
        right = self._expr_to_cpp(expr.right)
        return f"{right}({left})"

    def _gen_call_expr(self, expr: ast.CallExpr) -> str:
        # Closure parameters take their encrypted-ness from the call context:
        # map/zip_map/reduce closures see elements of the (possibly encrypted)
        # collection; chebyshev closures are plaintext approximation functions
        # evaluated on doubles.
        saved = None
        if isinstance(expr.func, ast.Ident) and expr.args:
            fname = expr.func.name
            closure = next((a.value for a in expr.args
                            if isinstance(a.value, ast.Closure)), None)
            if closure is not None and closure.params:
                if fname in ("map", "zip_map", "reduce"):
                    coll = expr.args[1].value if (fname == "reduce"
                                                  and len(expr.args) > 1) \
                        else expr.args[0].value
                    st = self._struct_enc_state(coll)
                    saved = self._push_named_bindings(
                        {p.name: st for p in closure.params})
                elif fname == "chebyshev":
                    saved = self._push_named_bindings(
                        {p.name: False for p in closure.params})
        try:
            return self._gen_call_expr_impl(expr)
        finally:
            if saved:
                self._pop_loop_bindings(saved)

    def _gen_linear_transform(self, fname: str, ast_args, args: list[str]) -> str:
        """linear_transform(ct, diagonals, bstep) and linear_transforms(ct,
        sets, bstep): the baby-step giant-step diagonal product

            y = sum_g Rot( sum_b Rot(ct, b) * d[g*bstep + b], g*bstep )

        for b in [0, bstep), over the diagonals d (a vec<vec<f64>>, d[k] the
        diagonal of rotation k already counter-rotated by its giant step
        g*bstep). The helpers it calls are in nb_shared.h: the OpenFHE
        backend runs the loop, sharing the baby rotations; the fideslib
        backend hands it to the facade's fused LinearTransformInPlace /
        LinearTransformMany (cpu and cuda engines; the loop on haze)."""
        if len(args) != 3:
            raise CodegenError(
                f"{fname}(ct, diagonals, bstep) takes three arguments, got {len(args)}")
        if not self._is_encrypted_expr(ast_args[0].value):
            raise CodegenError(f"{fname}: the first argument must be a ciphertext")
        ct, diags, bstep = args
        if self._plain_mode:
            return f"nb_plain::{fname}({ct}, {diags}, {bstep})"
        return f"nb_{fname}(cc, {ct}, {diags}, static_cast<uint32_t>({bstep}))"

    def _user_call_args(self, target: ast.FnDecl, call_args: list[ast.Arg]) -> list[str]:
        """The C++ arguments of a call of a user function with named
        arguments: in the order of its parameters, a skipped parameter
        before the last one given taking its default."""
        params = [p.name for p in target.params]
        given: dict = {}
        positional = [a for a in call_args if not a.name]
        if len(positional) > len(params):
            raise CodegenError(f"{target.name}() takes {len(params)} arguments, "
                               f"{len(positional)} given")
        for name, a in zip(params, positional):
            given[name] = a.value
        for a in call_args:
            if not a.name:
                continue
            if a.name not in params:
                raise CodegenError(f"{target.name}() has no parameter {a.name!r}")
            if a.name in given:
                raise CodegenError(f"{target.name}(): parameter {a.name!r} given twice")
            given[a.name] = a.value
        last = max(i for i, n in enumerate(params) if n in given)
        out = []
        for p in target.params[:last + 1]:
            if p.name in given:
                out.append(self._expr_to_cpp(given[p.name]))
            elif p.default is not None:
                out.append(self._expr_to_cpp(p.default))
            else:
                raise CodegenError(f"{target.name}(): no value for its parameter {p.name!r}")
        return out

    def _gen_call_expr_impl(self, expr: ast.CallExpr) -> str:
        func = self._expr_to_cpp(expr.func)
        target = (self._fn_sigs.get(expr.func.name)
                  if isinstance(expr.func, ast.Ident) else None)
        if target is not None and any(a.name for a in expr.args):
            # A user function's parameters are C++ positional parameters.
            args = self._user_call_args(target, expr.args)
        else:
            args = [self._expr_to_cpp(a.value) for a in expr.args]
        named = {a.name: self._expr_to_cpp(a.value) for a in expr.args if a.name}

        if isinstance(expr.func, ast.Ident):
            fname = expr.func.name
            # Map built-in FHE functions
            if fname == "rotate":
                if self._plain_mode:
                    return f"nb_plain::rotate({', '.join(args)})"
                return f"cc->{FHE_ROTATE}({', '.join(args)})"
            if fname == "bootstrap":
                if "bootstrap" not in self.requires:
                    raise CodegenError(
                        "bootstrap(ct) needs `bootstrap` in the requires "
                        "declaration (it drives key generation and setup)")
                if self._plain_mode:
                    return f"({args[0]})"  # a refresh is the identity on values
                return self._gen_bootstrap_call(expr, args[0])
            if fname == "relin":
                if self._plain_mode:
                    return f"({args[0]})"
                # relin does in-place, but if used as expression value, wrap
                return (f"[&]() {{ auto tmp = {args[0]}; "
                        f"cc->{FHE_RELIN}(tmp); return tmp; }}()")
            if fname == "chebyshev":
                return self._gen_chebyshev(expr.args, expr)
            if fname in ("linear_transform", "linear_transforms"):
                return self._gen_linear_transform(fname, expr.args, args)
            if fname == "slot_sum":
                if self._plain_mode:
                    return f"nb_plain::slot_sum({', '.join(args)})"
                if self._fideslib:
                    self._fideslib_unsupported("slot_sum (EvalSum)")
                return f"cc->EvalSum({', '.join(args)})"
            if fname == "encrypt":
                return self._gen_encrypt(expr.args)
            if fname == "decrypt":
                return self._gen_decrypt(expr.args)
            if fname == "reduce":
                return self._gen_reduce(expr.args)
            if fname == "clone":
                if self._plain_mode:
                    return f"({args[0]})"  # value semantics: copy is a copy
                # clone on a vector of ciphertexts: deep copy
                return (f"[&]() {{ auto v = {args[0]}; "
                        f"for (auto& ct : v) if (ct) ct = ct->Clone(); "
                        f"return v; }}()")
            if fname == "zero":
                if self._plain_mode:
                    return "std::vector<double>{}"
                return "Ciphertext<DCRTPoly>()"

            # Running sums (statement-level call, modifies in-place)
            if fname == "running_sums":
                stride_val = named.get("stride", args[1] if len(args) > 1 else "1")
                depth_val = named.get("depth", args[2] if len(args) > 2 else "0")
                return (f"[&]() {{ RunningSums _rs(cc, {stride_val}, {depth_val}); "
                        f"_rs.eval_in_place({args[0]}); }}()")

            # Standard library mappings
            if fname == "len":
                return f"{args[0]}.size()"
            if fname == "rows":
                return f"{args[0]}.size()"
            if fname == "round":
                return f"std::round({', '.join(args)})"
            if fname == "ceil_div":
                return f"(({args[0]} + {args[1]} - 1) / {args[1]})"
            if fname == "log2":
                return f"static_cast<int>(std::log2({args[0]}))"
            if fname == "exp":
                return f"std::exp({', '.join(args)})"
            if fname == "abs":
                return f"std::abs({', '.join(args)})"
            if fname == "sort":
                return (f"[&]() {{ auto v = {args[0]}; "
                        f"std::sort(v.begin(), v.end()); return v; }}()")
            if fname == "argmax":
                return (f"[&]() {{ auto v = {args[0]}; "
                        f"auto it = std::max_element(v.begin(), v.end()); "
                        f"return std::make_pair("
                        f"static_cast<uint32_t>(std::distance(v.begin(), it)), *it); }}()")
            if fname == "vec_zeros":
                # vec_zeros<T>(n) -> std::vector<T>(n)
                if expr.type_args:
                    inner = self._type_to_cpp(expr.type_args[0])
                    return f"std::vector<{inner}>({args[0]})"
                return f"std::vector<double>({args[0]}, 0.0)"
            if fname == "mat_zeros":
                if expr.type_args:
                    inner = self._type_to_cpp(expr.type_args[0])
                    return (f"std::vector<std::vector<{inner}>>"
                            f"({args[0]}, std::vector<{inner}>({args[1]}, 0))")
                return (f"std::vector<std::vector<double>>"
                        f"({args[0]}, std::vector<double>({args[1]}, 0.0))")
            if fname == "stride":
                return (f"[&]() {{ std::vector<int> r; "
                        f"for (auto i = {args[0]}; i < {args[1]}; i += {args[2]}) "
                        f"r.push_back(i); return r; }}()")
            if fname == "n_slots":
                return f"n_slots({args[0]})"
            if fname == "n_ctxts":
                return f"n_ctxts({args[0]})"
            if fname == "n_cols":
                return f"n_cols({args[0]})"
            if fname == "max_n_match":
                return f"max_n_match({args[0]})"
            if fname == "instance":
                return f"instance({args[0]})"
            if fname == "datadir":
                return f"datadir({args[0]})"
            if fname == "iodir":
                return f"iodir({args[0]})"
            if fname == "keydir":
                return f"keydir({args[0]})"
            if fname == "encdir":
                return f"encdir({args[0]})"
            if fname == "root":
                return "root()"

            # FHE built-in operations
            if fname == "negate":
                if self._plain_mode:
                    return f"nb_plain::negate({args[0]})"
                return f"cc->EvalNegate({args[0]})"
            if fname == "mul_monomial":
                if self._fideslib:
                    return f"cc->MultByMonomial({args[0]}, {args[1]})"
                return f"cc->GetScheme()->MultByMonomial({args[0]}, {args[1]})"
            if fname == "compress":
                # keep `towers` towers (default 1): the modulus a result that
                # is only added and rotated from here on needs
                towers = args[1] if len(args) > 1 else "1"
                return f"cc->Compress({args[0]}, {towers})"
            if fname == "mul_coeffs":
                # ct * the plaintext whose polynomial has these coefficients,
                # encoded at the ciphertext's level like a plaintext vector
                return (f"[&]() {{ auto _ct = {args[0]}; const std::vector<double>& _v = {args[1]}; "
                        f"const uint32_t _n = cc->GetRingDimension(); "
                        f"auto _pt = cc->MakeCKKSPackedPlaintext(nb_coeffs::to_slots(_v, _n), 1, "
                        f"_ct->GetLevel(), nullptr, _n / 2); "
                        f"nb_recipe::coefficients(&_pt, _v); return cc->{FHE_MUL}(_ct, _pt); }}()")
            if fname == "encrypt_coeffs":
                return self._gen_encrypt(expr.args, coefficients=True)
            if fname == "decrypt_coeffs":
                return self._gen_decrypt(expr.args, coefficients=True)

            # Type-parameterized functions
            if fname == "load_matrix":
                if expr.type_args:
                    inner = self._type_to_cpp(expr.type_args[0])
                    # Detect text vs binary by file extension in the path arg
                    path_arg = args[0] if args else ""
                    if '.txt' in path_arg or '.csv' in path_arg:
                        return f"read_text_matrix<{inner}>({', '.join(args)})"
                    return f"read2vecs<{inner}>({', '.join(args)})"
                return f"read2vecs<double>({', '.join(args)})"
            if fname == "load_vec":
                if expr.type_args:
                    inner = self._type_to_cpp(expr.type_args[0])
                    return f"read1vec<{inner}>({', '.join(args)})"
                return f"read1vec<double>({', '.join(args)})"

            if fname == "load_model":
                path = args[0] if args else '"model.bin"'
                return f"load_kitnet_model({path})"

            # DSL built-ins: load, save, print, etc.
            if fname == "load":
                return self._gen_load(expr.args)
            if fname == "load_all":
                return self._gen_load_all(expr.args)
            if fname == "save":
                return self._gen_save(expr.args)
            if fname == "save_secret_key":
                if self._plain_mode:
                    return "((void)0)"  # no keys in the cleartext reference
                return self._gen_save_secret_key(expr.args)
            if fname == "load_secret_key":
                if self._plain_mode:
                    return "0  /* no secret key in reference */"
                return self._gen_load_secret_key(expr.args)
            if fname == "print":
                return f"std::cout << {args[0]} << std::endl"
            if fname == "keygen":
                return self._gen_keygen()

            # Slot replicator construction — needs cc and vector<int> degrees
            if fname == "slot_replicator":
                input_reps = named.get("input_reps", args[1] if len(args) > 1 else "1")
                return (f"DFSSlotReplicator(cc, "
                        f"std::vector<int>({args[0]}.begin(), {args[0]}.end()), "
                        f"{input_reps})")

            # slot_mask with named args
            if fname == "slot_mask":
                row_range = named.get("row_range", "")
                if row_range:
                    # row_range is a range expression rendered as "/* range ... */"
                    # Try to extract from the actual AST instead
                    range_arg = next((a for a in expr.args if a.name == "row_range"), None)
                    if range_arg and isinstance(range_arg.value, ast.RangeExpr):
                        rstart = self._expr_to_cpp(range_arg.value.start)
                        rend = self._expr_to_cpp(range_arg.value.end)
                        return f"slot_mask({args[0]}, {args[1]}, {rstart}, {rend})"
                return f"slot_mask({', '.join(args)})"

            # map and zip_map
            if fname == "map":
                collection = args[0]
                fn_arg = args[1] if len(args) > 1 else ""
                # Check if the second arg is 'relin'
                relin_arg = expr.args[1].value if len(expr.args) > 1 else None
                if isinstance(relin_arg, ast.Ident) and relin_arg.name == "relin":
                    return (f"[&]() {{ auto v = {collection}; "
                            f"for (auto& ct : v) cc->RelinearizeInPlace(ct); "
                            f"return v; }}()")
                # Check for closure with FHE ops
                if isinstance(relin_arg, ast.Closure) and isinstance(relin_arg.body, ast.BinaryExpr):
                    op = relin_arg.body.op
                    p = relin_arg.params[0].name if relin_arg.params else "x"
                    right_val = self._expr_to_cpp(relin_arg.body.right)
                    if op == "-" and self._is_encrypted_expr(expr.args[0].value):
                        return (f"[&]() {{ decltype({collection}) r; "
                                f"for (auto& {p} : {collection}) "
                                f"r.push_back(cc->EvalSub({p}, {right_val})); "
                                f"return r; }}()")
                    if op == "+" and self._is_encrypted_expr(expr.args[0].value):
                        return (f"[&]() {{ decltype({collection}) r; "
                                f"for (auto& {p} : {collection}) "
                                f"r.push_back(cc->EvalAdd({p}, {right_val})); "
                                f"return r; }}()")
                    if op == "*" and self._is_encrypted_expr(expr.args[0].value):
                        return (f"[&]() {{ decltype({collection}) r; "
                                f"for (auto& {p} : {collection}) "
                                f"r.push_back(cc->EvalMult({p}, {right_val})); "
                                f"return r; }}()")
                return (f"[&]() {{ decltype({collection}) r; "
                        f"for (auto& x : {collection}) r.push_back({fn_arg}(x)); "
                        f"return r; }}()")

            if fname == "zip_map":
                a_coll = args[0]
                b_coll = args[1] if len(args) > 1 else ""
                # Get the closure AST to determine if we need FHE ops
                closure_arg = expr.args[2].value if len(expr.args) > 2 else None
                if isinstance(closure_arg, ast.Closure) and isinstance(closure_arg.body, ast.BinaryExpr):
                    op = closure_arg.body.op
                    p1 = closure_arg.params[0].name if closure_arg.params else "a"
                    p2 = closure_arg.params[1].name if len(closure_arg.params) > 1 else "b"
                    # FHE binary ops on ciphertext collections
                    if op == "*" and self._is_encrypted_expr(expr.args[0].value):
                        return (f"[&]() {{ decltype({a_coll}) r; "
                                f"for (size_t i = 0; i < {a_coll}.size(); i++) "
                                f"r.push_back(cc->EvalMult({a_coll}[i], {b_coll}[i])); "
                                f"return r; }}()")
                    if op == "+" and self._is_encrypted_expr(expr.args[0].value):
                        return (f"[&]() {{ decltype({a_coll}) r; "
                                f"for (size_t i = 0; i < {a_coll}.size(); i++) "
                                f"r.push_back(cc->EvalAdd({a_coll}[i], {b_coll}[i])); "
                                f"return r; }}()")
                fn_arg = args[2] if len(args) > 2 else ""
                return (f"[&]() {{ decltype({a_coll}) r; "
                        f"for (size_t i = 0; i < {a_coll}.size(); i++) "
                        f"r.push_back({fn_arg}({a_coll}[i], {b_coll}[i])); "
                        f"return r; }}()")

            # transpose and batch as standalone calls
            if fname == "transpose":
                return f"transpose_matrix({', '.join(args)})"
            if fname == "batch":
                return f"batch_rows({', '.join(args)})"
            if fname == "tile":
                return f"tile({', '.join(args)})"
            if fname == "bsgs_diagonals":
                if len(args) != 11:
                    raise CodegenError(
                        "bsgs_diagonals(w, row0, col0, width, count, bstep, region, length, r_lo, r_hi, s) "
                        f"takes eleven arguments, got {len(args)}")
                return f"nb_bsgs_diagonals({', '.join(args)})"
            if fname == "str":
                return f"std::to_string({args[0]})"
            if fname == "prepend_column":
                return f"prepend_column({', '.join(args)})"
            if fname == "scale":
                return f"scale_batched({', '.join(args)})"

            # enumerate
            if fname == "enumerate":
                return args[0] if args else "/* enumerate */"

            # extern_call("func_name", arg1, arg2, ...) -> func_name(cc, arg1, arg2, ...)
            if fname == "extern_call":
                if args:
                    ext_name = args[0].strip('"')
                    ext_args = args[1:]
                    return f"{ext_name}(cc, {', '.join(ext_args)})" if ext_args else f"{ext_name}(cc)"
                return "/* extern_call: missing function name */"

            # FHE shared functions need cc as first arg (not in the
            # cleartext reference, which has no crypto context).
            if not self._plain_mode:
                if base_name(fname) in FHE_SHARED_FNS:
                    return f"{fname}(cc, {', '.join(args)})"
                # An extern wrapper is handled below: the C++ function it
                # delegates to is global and keeps the extern's own name,
                # whatever module the wrapper lives in.
                fhe_fn = next((f for f in self.shared_fns
                               if self._decl_name(f) == fname
                               and not self._is_extern_wrapper(f)), None)
                if fhe_fn and self._fn_uses_fhe(fhe_fn):
                    return f"{fname}(cc, {', '.join(args)})"
                # A server stage takes the context whatever its signature.
                callee = next((s for s in self.stages
                               if self._decl_name(s.fn) == fname), None)
                if callee is not None and callee.domain == Domain.SERVER:
                    return f"{func}({', '.join(['cc'] + args)})"

            # Extern wrapper functions: call the external C++ function with cc
            ext_fn = next((f for f in self.shared_fns
                           if self._decl_name(f) == fname and self._is_extern_wrapper(f)), None)
            if ext_fn:
                ext_name = self._get_extern_call_name(ext_fn) or fname
                return f"{ext_name}(cc, {', '.join(args)})"

        return f"{func}({', '.join(args)})"

    def _gen_method_call(self, expr: ast.MethodCall) -> str:
        obj = self._expr_to_cpp(expr.obj)
        args = [self._expr_to_cpp(a.value) for a in expr.args]
        method = expr.method

        # Map common methods
        if method == "push":
            return f"{obj}.push_back({', '.join(args)})"
        if method == "size":
            return f"{obj}.size()"
        if method == "rev":
            # Usually handled in for-loop context
            return f"{obj}"
        if method == "override":
            # scheme.override(security: not_set, depth: D, ring_dim: N) — assign
            # the corresponding mutable scheme variables (declared in _gen_fn_impl).
            # ring_dim override is intentionally a no-op: ring_dim is taken from
            # the Instance struct, which is the single source of truth.
            named_args = {}
            for a in expr.args:
                if a.name:
                    named_args[a.name] = self._expr_to_cpp(a.value)
            assigns = []
            if named_args.get("security") == "not_set":
                assigns.append("_sec_level = HEStd_NotSet")
            if "depth" in named_args:
                assigns.append(f"_nb_depth = {named_args['depth']}")
            if assigns:
                return ", ".join(assigns)
            return f"/* scheme.override({', '.join(args)}) */"
        if method == "replicate":
            return f"{obj}.replicate({', '.join(args)})"

        return f"{obj}.{method}({', '.join(args)})"

    def _gen_closure(self, expr: ast.Closure) -> str:
        params = []
        for p in expr.params:
            if p.type_ann:
                params.append(f"{self._type_to_cpp(p.type_ann)} {p.name}")
            else:
                params.append(f"auto {p.name}")
        if isinstance(expr.body, ast.Block):
            # Multi-statement closure
            saved_out = self.out
            saved_indent = self.indent_level
            self.out = io.StringIO()
            self.indent_level = 0
            self._gen_block_contents(expr.body)
            body_str = self.out.getvalue().rstrip()
            self.out = saved_out
            self.indent_level = saved_indent
            return f"[&]({', '.join(params)}) {{ {body_str} }}"
        else:
            body = self._expr_to_cpp(expr.body)
            return f"[&]({', '.join(params)}) {{ return {body}; }}"

    def _gen_for_expr_inline(self, expr: ast.ForExpr) -> str:
        saved = self._push_loop_bindings(expr.pattern.names, expr.iterable)
        try:
            return self._gen_for_expr_inline_impl(expr)
        finally:
            self._pop_loop_bindings(saved)

    def _gen_for_expr_inline_impl(self, expr: ast.ForExpr) -> str:
        """Generate a for-expression inline as an IIFE."""
        has_destructure = len(expr.pattern.names) == 2
        if has_destructure:
            idx_var = expr.pattern.names[0]
            val_var = expr.pattern.names[1]
        else:
            val_var = expr.pattern.names[0]
            idx_var = None

        body_stmts = expr.body.stmts if expr.body else []

        # Build a lambda
        saved_out = self.out
        saved_indent = self.indent_level
        self.out = io.StringIO()
        self.indent_level = 1

        # Determine element type from body
        last_expr_str = ""
        inner_is_for = False
        if body_stmts:
            last = body_stmts[-1]
            if isinstance(last, ast.ExprStmt):
                last_expr_str = self._expr_to_cpp(last.expr)
            elif isinstance(last, ast.ForStmt):
                # Nested for-statement that collects results (e.g., nested encrypt loops)
                # Convert to ForExpr and generate as inline IIFE
                inner_for_expr = ast.ForExpr(
                    loc=last.loc, pattern=last.pattern,
                    iterable=last.iterable, body=last.body)
                last_expr_str = self._gen_for_expr_inline(inner_for_expr)
                inner_is_for = True

        # Determine result type hint for the vector
        # Use Ciphertext<DCRTPoly> for FHE functions, otherwise auto-deduced
        result_elem_type = "auto"
        if last_expr_str:
            if inner_is_for:
                # Nested for produces a vector; outer collects vectors of vectors
                result_elem_type = f"std::vector<{self._ct_type()}>"
            elif body_stmts:
                last = body_stmts[-1]
                last_ast = last.expr if isinstance(last, ast.ExprStmt) else last
                if self._is_encrypted_expr(last_ast):
                    result_elem_type = self._ct_type()

        # Helper to generate result vector type
        def result_type_decl():
            if result_elem_type == "auto":
                return "std::vector<decltype(0)> _result;  // auto-deduced"
            return f"std::vector<{result_elem_type}> _result;"

        # Helper to wrap body with optional index tracking
        def gen_loop_body(include_push=True):
            if has_destructure:
                self.wl(f"size_t {idx_var} = 0;")
            for s in (body_stmts[:-1] if include_push and last_expr_str else body_stmts):
                self._gen_stmt(s)
            if include_push and last_expr_str:
                self.wl(f"_result.push_back({last_expr_str});")
            if has_destructure:
                self.wl(f"{idx_var}++;")

        if isinstance(expr.iterable, ast.RangeExpr):
            start = self._expr_to_cpp(expr.iterable.start)
            end = self._expr_to_cpp(expr.iterable.end)
            op = "<=" if expr.iterable.inclusive else "<"

            if last_expr_str:
                self.wl(result_type_decl())
                self.wl(f"for (auto {val_var} = {start}; {val_var} {op} {end}; {val_var}++) {{")
                self.indent()
                gen_loop_body(include_push=True)
                self.dedent()
                self.wl("}")
                self.wl("return _result;")
            else:
                self.wl(f"for (auto {val_var} = {start}; {val_var} {op} {end}; {val_var}++) {{")
                self.indent()
                gen_loop_body(include_push=False)
                self.dedent()
                self.wl("}")
        else:
            # Resolve enumerate() to get the actual collection
            iterable_expr = expr.iterable
            if (isinstance(iterable_expr, ast.CallExpr) and
                isinstance(iterable_expr.func, ast.Ident) and
                iterable_expr.func.name == "enumerate"):
                # enumerate(coll) → iterate over coll with index
                iterable = self._expr_to_cpp(iterable_expr.args[0].value) if iterable_expr.args else "/* enumerate */"
            else:
                iterable = self._expr_to_cpp(iterable_expr)

            if last_expr_str:
                self.wl(result_type_decl())
                if has_destructure:
                    self.wl(f"{{ size_t {idx_var} = 0;")
                self.wl(f"for (auto& {val_var} : {iterable}) {{")
                self.indent()
                for s in body_stmts[:-1]:
                    self._gen_stmt(s)
                self.wl(f"_result.push_back({last_expr_str});")
                if has_destructure:
                    self.wl(f"{idx_var}++;")
                self.dedent()
                self.wl("}")
                if has_destructure:
                    self.wl("}")
                self.wl("return _result;")
            else:
                if has_destructure:
                    self.wl(f"{{ size_t {idx_var} = 0;")
                self.wl(f"for (auto& {val_var} : {iterable}) {{")
                self.indent()
                for s in body_stmts:
                    self._gen_stmt(s)
                if has_destructure:
                    self.wl(f"{idx_var}++;")
                self.dedent()
                self.wl("}")
                if has_destructure:
                    self.wl("}")

        loop_code = self.out.getvalue()
        self.out = saved_out
        self.indent_level = saved_indent

        return f"[&]() {{ {loop_code.strip()} }}()"

    def _gen_if_expr_inline(self, expr: ast.IfExpr) -> str:
        """Generate an if-expression as a ternary or IIFE."""
        cond = self._expr_to_cpp(expr.condition)
        then_val = self._block_result_expr(expr.then_block)
        else_val = self._block_result_expr(expr.else_block) if expr.else_block else None

        if then_val and else_val:
            then_cpp = self._expr_to_cpp(then_val)
            else_cpp = self._expr_to_cpp(else_val)
            return f"(({cond}) ? {then_cpp} : {else_cpp})"

        return f"/* if-expr */"

    def _gen_match_expr_inline(self, expr: ast.MatchExpr) -> str:
        """Generate a match expression inline as a lambda with switch."""
        subject = self._expr_to_cpp(expr.subject)
        # For multi-statement arms, generate the lambda body using the
        # normal block codegen infrastructure (so let-rebinding etc. work).
        saved_out = self.out
        saved_indent = self.indent_level
        self.out = io.StringIO()
        self.indent_level = 0

        self.wl(f"switch ({subject}) {{")
        self.indent()
        for arm in expr.arms:
            if self._is_wildcard(arm.pattern):
                self.wl("default: {")
            elif isinstance(arm.pattern, ast.IdentPattern):
                self.wl(f"case {arm.pattern.name}: {{")
            elif isinstance(arm.pattern, ast.LiteralPattern):
                self.wl(f"case {self._expr_to_cpp(arm.pattern.value)}: {{")
            else:
                self.wl("default: {")

            self.indent()
            if isinstance(arm.body, ast.Block):
                stmts = arm.body.stmts
                if stmts:
                    for s in stmts[:-1]:
                        self._gen_stmt(s)
                    last = stmts[-1]
                    if isinstance(last, ast.ExprStmt):
                        val = self._expr_to_cpp(last.expr)
                        self.wl(f"return {val};")
                    elif isinstance(last, ast.ReturnStmt):
                        self._gen_stmt(last)
                    else:
                        self._gen_stmt(last)
            elif isinstance(arm.body, ast.Expr):
                self.wl(f"return {self._expr_to_cpp(arm.body)};")
            self.wl("break; }")
            self.dedent()

        has_default = any(self._is_wildcard(arm.pattern) for arm in expr.arms)
        if not has_default:
            self.wl("default: __builtin_unreachable();")
        self.dedent()
        self.wl("}")

        switch_code = self.out.getvalue()
        self.out = saved_out
        self.indent_level = saved_indent

        return f"[&]() {{ {switch_code.strip()} }}()"

    # ===== FHE-specific code generation helpers =====

    def _gen_chebyshev(self, args: list[ast.Arg], call=None) -> str:
        named = {a.name: self._expr_to_cpp(a.value) for a in args if a.name}
        positional = [self._expr_to_cpp(a.value) for a in args if not a.name]

        func = positional[0] if len(positional) > 0 else "func"
        ct = positional[1] if len(positional) > 1 else named.get("ct", "ct")
        domain = named.get("domain", "{-1.0, 1.0}")
        # Degree precedence: explicit degree: arg, else the degree the
        # semantic analyzer selected from a max_error: target (annotated on
        # the call node), else the legacy default.
        selected = getattr(call, "_nb_selected_degree", None) if call else None
        degree = named.get("degree",
                           str(selected) if selected is not None else "59")

        lower, upper = "-1.0", "1.0"
        if domain.startswith("{") or domain.startswith("["):
            clean = domain.strip("{}[]")
            parts = clean.split(",")
            if len(parts) == 2:
                lower, upper = parts[0].strip(), parts[1].strip()

        if self._plain_mode:
            # Ground truth applies the TRUE function elementwise — the real
            # circuit approximates it, so reference comparison bounds the
            # approximation + noise error together.
            return f"nb_plain::apply({ct}, {func})"
        if self._fideslib:
            # The facade has the two halves of EvalChebyshevFunction: the
            # interpolant's coefficients, then the series.
            return (f"[&]() {{ std::function<double(double)> _f = {func}; "
                    f"auto _coef = CryptoContextImpl<DCRTPoly>::GetChebyshevCoefficients("
                    f"_f, {lower}, {upper}, {degree}); "
                    f"return cc->EvalChebyshevSeries({ct}, _coef, {lower}, {upper}); }}()")
        return f"cc->EvalChebyshevFunction({func}, {ct}, {lower}, {upper}, {degree})"

    def _gen_encrypt(self, args: list[ast.Arg], coefficients: bool = False) -> str:
        named = {a.name: self._expr_to_cpp(a.value) for a in args if a.name}
        positional_args = [a for a in args if not a.name]
        positional = [self._expr_to_cpp(a.value) for a in positional_args]
        pk = positional[0] if positional else "pk"
        data = positional[1] if len(positional) > 1 else "data"
        level = named.get("level", "0")
        # Determine how to construct the data vector:
        # If the source is an array literal like [val], use brace-init: std::vector<double>{val}
        # Otherwise assume it's already a vector and copy-construct
        data_ast = positional_args[1].value if len(positional_args) > 1 else None
        if isinstance(data_ast, ast.ArrayLiteral):
            data_init = f"std::vector<double>{data}"
            data_bind = ""
        else:
            # Bind the source once (it may be a call), then convert through
            # iterators so element types such as float widen to double.
            data_bind = f"const auto& _src = {data}; "
            data_init = "std::vector<double>(_src.begin(), _src.end())"
        if self._plain_mode:
            if data_bind:
                return f"[&]() {{ {data_bind}return {data_init}; }}()"
            return data_init  # the slot vector IS the "ciphertext"
        # encrypt_coeffs: `data` holds the polynomial's ring_dim coefficients;
        # the plaintext packs their ring_dim / 2 complex slot values
        if coefficients:
            encode = (f"MakeCKKSPackedPlaintext(nb_coeffs::to_slots(_data, _cc->GetRingDimension()), 1, {level}, "
                      f"nullptr, _cc->GetRingDimension() / 2)")
        else:
            encode = f"MakeCKKSPackedPlaintext(_data, 1, {level})"
        if self._fideslib:
            # The facade's Encrypt takes the plaintext by non-const reference.
            return (f"[&]() {{ auto _cc = nb_fideslib::context(); "
                    f"{data_bind}auto _data = {data_init}; "
                    f"auto _pt = _cc->{encode}; "
                    f"return _cc->Encrypt({pk}, _pt); }}()")
        return (f"[&]() {{ auto _cc = {pk}->GetCryptoContext(); "
                f"{data_bind}auto _data = {data_init}; "
                f"return _cc->Encrypt({pk}, "
                f"_cc->{encode}); }}()")

    def _gen_decrypt(self, args: list[ast.Arg], coefficients: bool = False) -> str:
        positional = [self._expr_to_cpp(a.value) for a in args if not a.name]
        sk = positional[0] if positional else "sk"
        ct = positional[1] if len(positional) > 1 else "ct"
        if self._plain_mode:
            return f"({ct})"  # already a slot vector
        # decrypt_coeffs: the decrypted polynomial's ring_dim coefficients,
        # from every slot's complex value (the scheme's data_type: complex)
        if self._fideslib:
            value = ("nb_coeffs::from_slots(pt->GetCKKSPackedValue(), nb_fideslib::context()->GetRingDimension())"
                     if coefficients else "pt->GetRealPackedValue()")
            return (f"[&]() {{ Plaintext pt; auto _ct = {ct}; "
                    f"nb_fideslib::context()->Decrypt({sk}, _ct, &pt); "
                    f"return {value}; }}()")
        value = (f"nb_coeffs::from_slots(pt->GetCKKSPackedValue(), {sk}->GetCryptoContext()->GetRingDimension())"
                 if coefficients else "pt->GetRealPackedValue()")
        return (f"[&]() {{ Plaintext pt; "
                f"{sk}->GetCryptoContext()->Decrypt({sk}, {ct}, &pt); "
                f"return {value}; }}()")

    def _gen_reduce(self, args: list[ast.Arg]) -> str:
        positional = [self._expr_to_cpp(a.value) for a in args if not a.name]
        op = positional[0] if positional else "std::plus<>()"
        vec = positional[1] if len(positional) > 1 else "vec"
        # For + on ciphertexts, use EvalAddInPlace accumulation
        if op in ("std::plus<>()", "+"):
            if self._plain_mode:
                return (f"[&]() {{ auto acc = {vec}[0]; "
                        f"for (size_t i = 1; i < {vec}.size(); i++) "
                        f"acc = nb_plain::add(acc, {vec}[i]); "
                        f"return acc; }}()")
            return (f"[&]() {{ auto acc = {vec}[0]; "
                    f"for (size_t i = 1; i < {vec}.size(); i++) "
                    f"cc->EvalAddInPlace(acc, {vec}[i]); "
                    f"return acc; }}()")
        return f"reduce({', '.join(positional)})"

    def _gen_load(self, args: list[ast.Arg]) -> str:
        """Generate serialization load for wire types."""
        positional = [a for a in args if not a.name]
        named = {a.name: self._expr_to_cpp(a.value) for a in args if a.name}
        from_path = named.get("from", "")

        type_name = "Unknown"
        index_expr = None
        if positional:
            type_expr = positional[0].value
            if isinstance(type_expr, ast.Ident):
                type_name = type_expr.name
            elif isinstance(type_expr, ast.IndexExpr):
                # EncryptedDB[batch_id] — indexed load
                if isinstance(type_expr.obj, ast.Ident):
                    type_name = type_expr.obj.name
                index_expr = self._expr_to_cpp(type_expr.index)
            else:
                type_name = self._expr_to_cpp(type_expr)

        # Wire lookup — layout is driven by FIELD TYPES, mirroring
        # _gen_serialize_wire (no name-based special cases).
        wire_def = self._wire_by_name(type_name)

        # Crypto-parameter wires (any wire carrying a CryptoContext) use the
        # canonical cc/pk/mk/rk key-file layout.
        if self._is_crypto_params_wire(wire_def):
            if self._plain_mode:
                return f"{type_name}{{}}"  # no crypto in the reference
            if self._current_fn and any(
                si.fn is self._current_fn and si.domain == Domain.SERVER
                for si in self.stages
            ):
                return f"{type_name}{{}}"  # no-op: keys already loaded in main()
            return self._gen_load_crypto_params(type_name, from_path)

        if wire_def and from_path:
            enc_fields = [f for f in wire_def.fields
                          if self._field_kind(f) == "enc"]
            # Explicit-file shortcut: a from: path naming a .bin file loads a
            # single-enc-field wire directly from that file (pairs with
            # save(..., to: <file>)).
            if (len(enc_fields) == 1 and len(wire_def.fields) == 1
                    and ('".bin"' in from_path or '.bin"' in from_path)):
                f0 = enc_fields[0]
                if self._plain_mode:
                    return (f"[&]() {{ {type_name} _w; "
                            f"_w.{f0.name} = nb_plain::read_slots("
                            f"fs::path({from_path}).string() + \".ref\"); "
                            f"return _w; }}()")
                return (f"[&]() {{ {type_name} _w; Ciphertext<DCRTPoly> _ct; "
                        f"Serial::DeserializeFromFile(fs::path({from_path}), _ct, SerType::BINARY); "
                        f"_w.{f0.name} = _ct; return _w; }}()")
            # A single-ciphertext wire from a computed path (no literal .bin
            # to tell): save(..., to: <path>) writes a file at <path> (the
            # cleartext twin: <path>.ref), a stage's result a directory with
            # {field}.bin in it. Which one it is is decided at run time.
            if len(enc_fields) == 1 and len(wire_def.fields) == 1:
                f0 = enc_fields[0]
                if self._plain_mode:
                    return (f"[&]() {{ {type_name} _w; fs::path _p = fs::path({from_path}); "
                            f"fs::path _f = _p.string() + \".ref\"; "
                            f"_w.{f0.name} = nb_plain::read_slots("
                            f"fs::is_regular_file(_f) ? _f : _p / \"{f0.name}.ref.bin\"); "
                            f"return _w; }}()")
                return (f"[&]() {{ {type_name} _w; fs::path _p = fs::path({from_path}); "
                        f"Ciphertext<DCRTPoly> _ct; "
                        f"Serial::DeserializeFromFile(fs::is_regular_file(_p) ? _p : _p / \"{f0.name}.bin\", "
                        f"_ct, SerType::BINARY); "
                        f"_w.{f0.name} = _ct; return _w; }}()")
            # Generic layout: {field}.bin / {field}_<i>.bin /
            # batchNNNN/{field}_NNNN.bin.
            ext = ".ref.bin" if self._plain_mode else ".bin"
            parts = [f"[&]() {{ {type_name} _w; fs::path _dir = fs::path({from_path}); "]
            for f in wire_def.fields:
                kind = self._field_kind(f)
                if kind == "enc":
                    if self._plain_mode:
                        parts.append(f'_w.{f.name} = nb_plain::read_slots(_dir / "{f.name}{ext}"); ')
                    else:
                        parts.append(
                            f"{{ Ciphertext<DCRTPoly> _ct; "
                            f'Serial::DeserializeFromFile(_dir / "{f.name}{ext}", _ct, SerType::BINARY); '
                            f"_w.{f.name} = _ct; }} ")
                elif kind == "vec_enc":
                    if self._plain_mode:
                        parts.append(
                            f"for (int _i = 0; ; _i++) {{ "
                            f'auto _f = _dir / ("{f.name}_" + std::to_string(_i) + "{ext}"); '
                            f"if (!fs::exists(_f)) break; "
                            f"_w.{f.name}.push_back(nb_plain::read_slots(_f)); }} ")
                    else:
                        parts.append(
                            f"for (int _i = 0; ; _i++) {{ "
                            f'auto _f = _dir / ("{f.name}_" + std::to_string(_i) + "{ext}"); '
                            f"if (!fs::exists(_f)) break; "
                            f"Ciphertext<DCRTPoly> _ct; Serial::DeserializeFromFile(_f, _ct, SerType::BINARY); "
                            f"_w.{f.name}.push_back(_ct); }} ")
                elif kind == "mat_enc":
                    inner = (f"_batch.push_back(nb_plain::read_slots(_f)); "
                             if self._plain_mode else
                             f"Ciphertext<DCRTPoly> _ct; Serial::DeserializeFromFile(_f, _ct, SerType::BINARY); "
                             f"_batch.push_back(_ct); ")
                    parts.append(
                        f"for (int _b = 0; ; _b++) {{ "
                        f"std::stringstream _bs; _bs << std::setw(4) << std::setfill('0') << _b; "
                        f'auto _bdir = _dir / ("batch" + _bs.str()); '
                        f"if (!fs::exists(_bdir)) break; "
                        f"std::remove_reference_t<decltype(_w.{f.name}[0])> _batch; "
                        f"for (int _i = 0; ; _i++) {{ "
                        f"std::stringstream _is; _is << std::setw(4) << std::setfill('0') << _i; "
                        f'auto _f = _bdir / ("{f.name}_" + _is.str() + "{ext}"); '
                        f"if (!fs::exists(_f)) break; "
                        f"{inner}}} "
                        f"_w.{f.name}.push_back(_batch); }} ")
                # plain fields: not round-tripped through wire files
            parts.append("return _w; }()")
            return "".join(parts)
        return f"/* load({type_name}) */"

    def _gen_load_crypto_params(self, type_name: str, path: str) -> str:
        return (f"[&]() {{ {type_name} p; "
                f'Serial::DeserializeFromFile({path} / "cc.bin", p.context, SerType::BINARY); '
                f'Serial::DeserializeFromFile({path} / "pk.bin", p.public_key, SerType::BINARY); '
                f"{{ std::ifstream mk({path} / \"mk.bin\", std::ios::binary); "
                f"p.context->DeserializeEvalMultKey(mk, SerType::BINARY); }} "
                f"{{ std::ifstream rk({path} / \"rk.bin\", std::ios::binary); "
                f"p.context->DeserializeEvalAutomorphismKey(rk, SerType::BINARY); }} "
                + ("nb_fideslib::set_context(p.context); " if self._fideslib else "")
                + f"return p; }}()")

    def _gen_load_all(self, args: list[ast.Arg]) -> str:
        """Generate load_all for intermediate results."""
        positional = [a for a in args if not a.name]
        named = {a.name: self._expr_to_cpp(a.value) for a in args if a.name}
        from_path = named.get("from", "")
        return (f"[&]() {{ std::vector<Ciphertext<DCRTPoly>> results; "
                f"for (int i = 0; fs::exists({from_path} / (std::to_string(i) + \".bin\")); i++) {{ "
                f"Ciphertext<DCRTPoly> ct; "
                f'Serial::DeserializeFromFile({from_path} / (std::to_string(i) + ".bin"), ct, SerType::BINARY); '
                f"results.push_back(ct); "
                f"}} return results; }}()")

    def _hw_save_stem(self, to_ast) -> str:
        """A readable stem for a save() destination's output name: the last
        path component's file name without its extension. A component built
        by concatenation (`"part_" + str(i) + ".bin"`) gives its literal
        pieces (`part`); one with no literal piece gives `save`. Distinct
        sites get distinct names whatever their stems
        (_hw_unique_probe_name), so the stem only has to be readable."""
        import re
        node = to_ast
        while isinstance(node, ast.BinaryExpr) and node.op == "/":
            node = node.right

        def literals(n):
            if isinstance(n, ast.StringLiteral):
                return [n.value]
            if isinstance(n, ast.BinaryExpr) and n.op == "+":
                return literals(n.left) + literals(n.right)
            return []

        text = "".join(literals(node)).rsplit("/", 1)[-1]
        if "." in text:
            text = text[:text.rindex(".")]
        if isinstance(node, ast.StringLiteral) and text:
            return text  # a literal file name: its stem as it is, as before
        stem = re.sub(r"[^A-Za-z0-9_]+", "_", text).strip("_")
        return stem or "save"

    @staticmethod
    def _hw_probe_name_cpp(name: str, loops: list[dict]) -> str:
        """The C++ expression of a save()'s probe name: the static name, and
        for a save() in loops `<name>__<var><value>` per enclosing loop, so
        every iteration probes its own live-out."""
        if not loops:
            return f'"{name}"'
        parts = "".join(f' + "__{f["var"]}" + std::to_string({f["var"]})'
                        for f in loops)
        return f'(std::string("{name}"){parts})'

    @staticmethod
    def _hw_iteration_names(name: str, loops: list[dict]):
        """The probe names a save() site can take, as a regex: the static name,
        or `<name>__<var><value>` per enclosing loop."""
        import re
        return re.compile(re.escape(name) + "".join(
            f"__{re.escape(f['var'])}-?[0-9]+" for f in loops))

    @staticmethod
    def _hw_sample_name(name: str, loops: list[dict]) -> str:
        return name + "".join(f"__{f['var']}0" for f in loops)

    def _hw_unique_probe_name(self, stem: str, loops: list[dict]) -> str:
        """A probe name for a new save() site: the file's stem, or, when an
        earlier site of the stage already takes it, `<stem>__<n>` with the
        first free n from 2. The first site keeps the bare stem, so a stage
        whose file names are distinct names its probes as before. A name is
        taken when any name the new site can probe (one per iteration in
        loops) is one an earlier site can probe."""
        sites = [(s["name"], s["loops"]) for s in self._hw_stage_saves] + [("result", [])]
        def clashes(name: str) -> bool:
            mine = self._hw_iteration_names(name, loops)
            for other, other_loops in sites:
                theirs = self._hw_iteration_names(other, other_loops)
                if (other == name
                        or theirs.fullmatch(self._hw_sample_name(name, loops))
                        or mine.fullmatch(self._hw_sample_name(other, other_loops))):
                    return True
            return False
        name, n = stem, 2
        while clashes(name):
            name, n = f"{stem}__{n}", n + 1
        return name

    def _register_hw_save(self, stem: str, path_cpp: str, to_ast,
                          field: str | None = None) -> str:
        """Record a @hardware save() site for main()'s replay-branch
        rehydration and return the C++ expression of its probe name.

        Each site gets its own probe name (_hw_unique_probe_name). A site in
        for-loops over ranges probes once per iteration; main() repeats the
        loops to rehydrate every file, so their bounds, like the path, must
        be computable in main() (stage args, consts and the enclosing loops'
        variables)."""
        if self._current_stage_domain != Domain.SERVER:
            raise CodegenError(
                f"@hardware stage '{self._current_fn.name}': save() replay "
                f"reconstruction needs the CryptoContext, which main() only "
                f"loads for @server stages — mark the stage @server")
        allowed = {p.name for p in self._current_fn.params} | {"inst"}
        allowed |= {c.name for c in self.consts}

        def unknown_idents(node, known):
            callees = {n.func.name for n in self._walk_ast(node)
                       if isinstance(n, ast.CallExpr) and isinstance(n.func, ast.Ident)}
            return {n.name for n in self._walk_ast(node)
                    if isinstance(n, ast.Ident)} - known - callees

        # Only a save() whose path uses a loop variable is one output per
        # iteration: one whose path ignores its loops writes the same file
        # each time and keeps a single name, as before.
        path_idents = {n.name for n in self._walk_ast(to_ast) if isinstance(n, ast.Ident)}
        loop_vars = {f["var"] for f in self._loop_frames if f["range"]}
        for f in self._loop_frames:
            if not f["range"]:
                loop_vars |= set(f["vars"])
        loops = list(self._loop_frames) if path_idents & loop_vars else []
        for f in loops:
            if not f["range"]:
                raise CodegenError(
                    f"@hardware stage '{self._current_fn.name}': save() inside a "
                    f"loop over {f['vars']}, which is not a range — main() must "
                    f"repeat the loop to rehydrate each file on a cache-valid run; "
                    f"loop over a range (for i in a..b) or return the value via "
                    f"the wire result instead")
        known = set(allowed)
        for f in loops:
            bad = unknown_idents(f["start_ast"], known) | unknown_idents(f["end_ast"], known)
            if bad:
                raise CodegenError(
                    f"@hardware stage '{self._current_fn.name}': save() inside "
                    f"'for {f['var']} in ...' whose bounds use stage-local "
                    f"variable(s) {sorted(bad)} — main() repeats the loop on a "
                    f"cache-valid run, so its bounds must be computable there "
                    f"(stage args, consts and outer loop variables only)")
            known.add(f["var"])
        unknown = unknown_idents(to_ast, known)
        if unknown:
            raise CodegenError(
                f"@hardware stage '{self._current_fn.name}': save() path uses "
                f"stage-local variable(s) {sorted(unknown)} — the path must be "
                f"computable in main() on a cache-valid run (stage args, consts "
                f"and enclosing range-loop variables only), or return the value "
                f"via the wire result instead")
        name = self._hw_unique_probe_name(stem, loops)
        self._hw_stage_saves.append({"name": name, "path": path_cpp,
                                     "field": field, "loops": loops})
        return self._hw_probe_name_cpp(name, loops)

    def _gen_save(self, args: list[ast.Arg]) -> str:
        """Generate serialization for wire types: save(WireType{...}, to: path).

        Inside an @hardware stage (record pass only — a cache-valid run never
        executes the stage body), each saved ciphertext is also probe()d so it
        becomes a live-out of the FHETCH trace; main()'s replay branch then
        reconstructs the same files via result()."""
        positional = [a for a in args if not a.name]
        named = {a.name: self._expr_to_cpp(a.value) for a in args if a.name}
        to_path = named.get("to", "")
        if not to_path:
            return f"/* save: missing 'to:' argument */"
        data_expr = self._expr_to_cpp(positional[0].value) if positional else "data"

        to_ast = next((a.value for a in args if a.name == "to"), None)
        hw = self._current_stage_hardware and not self._plain_mode

        # Determine wire type from the first positional argument
        type_name = None
        if positional and isinstance(positional[0].value, ast.StructLiteral):
            type_name = positional[0].value.type_name
        elif positional and isinstance(positional[0].value, ast.Ident):
            type_name = positional[0].value.name

        # Look up wire definition for single-ciphertext wire types
        if type_name:
            wire_def = self._wire_by_name(type_name)
            if wire_def:
                ct_fields = [f for f in wire_def.fields
                             if self._field_kind(f) == "enc"]
                if len(ct_fields) == 1:
                    field = ct_fields[0].name
                    if self._plain_mode:
                        return (f"nb_plain::write_slots("
                                f'fs::path({to_path}).string() + ".ref", '
                                f"{data_expr}.{field})")
                    if hw:
                        name = self._register_hw_save(self._hw_save_stem(to_ast), to_path, to_ast)
                        return (f"[&]() {{ auto _dir = {to_path}; "
                                f"fs::create_directories(_dir.parent_path()); "
                                f"auto&& _w = {data_expr}; "
                                f"Serial::SerializeToFile(_dir, _w.{field}, SerType::BINARY); "
                                f"niobium::compiler().probe({name}, _w.{field}); }}()")
                    return (f"[&]() {{ auto _dir = {to_path}; "
                            f"fs::create_directories(_dir.parent_path()); "
                            f"Serial::SerializeToFile(_dir, {data_expr}.{field}, SerType::BINARY); }}()")
                if len(ct_fields) > 1:
                    # Multi-field enc wire type — save each field to {dir}/{field_name}.bin
                    if hw:
                        names = {f.name: self._register_hw_save(f.name, to_path, to_ast,
                                                                field=f"{f.name}.bin")
                                 for f in ct_fields}
                        parts = [f"[&]() {{ auto _dir = fs::path({to_path}); "
                                 f"fs::create_directories(_dir); "
                                 f"auto&& _w = {data_expr}; "]
                        for f in ct_fields:
                            parts.append(
                                f'Serial::SerializeToFile(_dir / "{f.name}.bin", '
                                f"_w.{f.name}, SerType::BINARY); ")
                            parts.append(
                                f"niobium::compiler().probe({names[f.name]}, _w.{f.name}); ")
                        parts.append("}()")
                        return "".join(parts)
                    parts = [f"[&]() {{ auto _dir = fs::path({to_path}); "
                             f"fs::create_directories(_dir); "]
                    for f in ct_fields:
                        parts.append(
                            f'Serial::SerializeToFile(_dir / "{f.name}.bin", '
                            f"{data_expr}.{f.name}, SerType::BINARY); ")
                    parts.append("}()")
                    return "".join(parts)
        if hw and positional and self._is_encrypted_expr(positional[0].value):
            name = self._register_hw_save(self._hw_save_stem(to_ast), to_path, to_ast)
            return (f"[&]() {{ auto&& _ct = {data_expr}; "
                    f"Serial::SerializeToFile({to_path}, _ct, SerType::BINARY); "
                    f"niobium::compiler().probe({name}, _ct); }}()")
        return f"Serial::SerializeToFile({to_path}, {data_expr}, SerType::BINARY)"

    def _gen_save_secret_key(self, args: list[ast.Arg]) -> str:
        positional = [self._expr_to_cpp(a.value) for a in args]
        sk = positional[0] if positional else "sk"
        path = positional[1] if len(positional) > 1 else '"sk.bin"'
        return (f"[&]() {{ auto _p = fs::path({path}); "
                f"fs::create_directories(_p.parent_path()); "
                f"Serial::SerializeToFile(_p, {sk}, SerType::BINARY); }}()")

    def _gen_load_secret_key(self, args: list[ast.Arg]) -> str:
        positional = [self._expr_to_cpp(a.value) for a in args]
        path = positional[0] if positional else '"sk.bin"'
        # OpenFHE requires the CryptoContext to be loaded first.
        # If pubkeydir is a separate function (different from sk dir), use it for cc.
        fn_names = {f.name for f in self.shared_fns}
        if "pubkeydir" in fn_names and "seckeydir" in fn_names:
            cc_dir = "pubkeydir(inst)"
        else:
            cc_dir = "_skpath.parent_path()"
        return (f"[&]() {{ auto _skpath = fs::path({path}); "
                f"CryptoContext<DCRTPoly> _cc; "
                f'Serial::DeserializeFromFile({cc_dir} / "cc.bin", _cc, SerType::BINARY); '
                + ("nb_fideslib::set_context(_cc); " if self._fideslib else "")
                + f"PrivateKey<DCRTPoly> sk; "
                f"Serial::DeserializeFromFile(_skpath, sk, SerType::BINARY); "
                f"return sk; }}()")

    def _gen_keygen(self) -> str:
        """Generate key generation code as an IIFE returning a KeyPair."""
        # Check if the current function has a scheme.override with security: not_set
        has_security_override = self._fn_has_scheme_override(self._current_fn)
        # Determine which rotation keys are needed from requires capabilities
        has_replicate = "replicate" in self.requires
        has_running_sums = "running_sums" in self.requires

        # Read scheme configuration
        scheme_cfg = {}
        if self.scheme:
            for f in self.scheme.fields:
                scheme_cfg[f.key] = f.value

        # Security level — _sec_level (mutable) when an override is present,
        # otherwise the scheme's declared level.
        if has_security_override:
            sec_level = "_sec_level"
        else:
            sec_level = self._scheme_security_cpp()

        # Key distribution
        key_dist_val = scheme_cfg.get("key_dist", "uniform_ternary")
        key_dist_map = {
            "uniform_ternary": "UNIFORM_TERNARY",
            "sparse_ternary": "SPARSE_TERNARY",
            "gaussian": "GAUSSIAN",
        }
        key_dist = key_dist_map.get(str(key_dist_val), "UNIFORM_TERNARY")

        # Scaling technique
        scaling_val = scheme_cfg.get("scaling", "flexible_auto")
        scaling_map = {
            "flexible_auto": "FLEXIBLEAUTO",
            "fixed_auto": "FIXEDAUTO",
            "fixed_manual": "FIXEDMANUAL",
        }
        scaling = scaling_map.get(str(scaling_val), "FLEXIBLEAUTO")

        # Numeric parameters from scheme config. A scheme.override(depth: X)
        # makes the depth runtime-configurable via the mutable _nb_depth var.
        if self._fn_depth_override(self._current_fn) is not None:
            depth = "_nb_depth"
        else:
            depth = scheme_cfg.get("depth", 23)
        precision_raw = scheme_cfg.get("precision", 42)  # scaling_mod_size
        # Handle "54 bits" format
        precision = int(str(precision_raw).split()[0]) if precision_raw else 42
        first_mod_raw = scheme_cfg.get("first_mod", None)
        first_mod = int(str(first_mod_raw).split()[0]) if first_mod_raw else None

        has_bootstrap = "bootstrap" in self.requires
        lines = [
            "[&]() {",
            "    CCParams<CryptoContextCKKSRNS> parameters;",
            f"    parameters.SetSecretKeyDist({key_dist});",
            f"    parameters.SetSecurityLevel({sec_level});",
        ]
        if has_bootstrap:
            # `depth` is the budget left after a refresh; OpenFHE's own
            # bootstrap depth (for this level budget and key distribution)
            # comes on top so the refreshed ciphertext really has `depth`
            # levels. The budget is the scheme's bootstrap_budget (default 3).
            budget = self._bootstrap_budget()
            # One more level per extra iteration (OpenFHE's own example).
            extra = self._bootstrap_iterations() - 1
            # bootstrap_depth: the levels a refresh really consumes, when it is
            # less than OpenFHE's GetBootstrapDepth reserve (+1): measured, a
            # sparse-secret {3,3} refresh at 2^16 consumes 15 where the
            # reserve is 17, so `depth` alone would undersell the levels it
            # leaves. Then the chain is depth + bootstrap_depth levels.
            bdepth = scheme_cfg.get("bootstrap_depth")
            if bdepth is not None:
                bd = int(str(bdepth).split()[0])
                lines += [
                    f"    std::vector<uint32_t> _level_budget = {{{budget}, {budget}}};",
                    f"    parameters.SetMultiplicativeDepth({depth} + {bd}"
                    + (f" + {extra}" if extra else "") + ");",
                ]
            else:
                lines += [
                    f"    std::vector<uint32_t> _level_budget = {{{budget}, {budget}}};",
                    f"    parameters.SetMultiplicativeDepth({depth} + "
                    + ("lbcrypto::FHECKKSRNS::GetBootstrapDepth(_level_budget, "
                       f"lbcrypto::{key_dist})" if self._fideslib else
                       f"FHECKKSRNS::GetBootstrapDepth(_level_budget, {key_dist})")
                    + (f" + {extra}" if extra else "") + ");",
                ]
        else:
            lines.append(f"    parameters.SetMultiplicativeDepth({depth});")
        lines.append(f"    parameters.SetScalingModSize({precision});")
        if first_mod is not None:
            lines.append(f"    parameters.SetFirstModSize({first_mod});")
        ring_dim = scheme_cfg.get("ring_dim", None)
        # Does the Instance struct carry a ring_dim field (dynamic ring size)?
        # The Instance struct of the function being generated's module.
        _mod = self._current_fn.module if self._current_fn else self.root_module
        inst_struct = next((s for s in self.structs
                            if s.name == "Instance" and s.module == _mod), None)
        has_ring_dim_field = bool(inst_struct and any(
            f.name == "ring_dim" for f in inst_struct.fields))
        if ring_dim is not None:
            lines.append(f"    parameters.SetRingDim({ring_dim});")
        else:
            # Only emit SetRingDim if the Instance struct has a ring_dim field
            if has_ring_dim_field:
                lines.append("    parameters.SetRingDim(inst.ring_dim);")
        lines += [
            f"    parameters.SetScalingTechnique({scaling});",
            "    parameters.SetKeySwitchTechnique(HYBRID);",
        ]
        # data_type: complex keeps the imaginary part of every slot (CKKS's
        # default, real, discards it at decryption): a coefficient-domain
        # plaintext (encrypt_coeffs, mul_coeffs, decrypt_coeffs) uses both.
        data_type = str(scheme_cfg.get("data_type", "real"))
        if data_type not in ("real", "complex"):
            raise CodegenError(f"scheme data_type: {data_type}: real or complex")
        if data_type == "complex":
            lines.append("    parameters.SetCKKSDataType(COMPLEX);")
        # key_switch_digits: HYBRID key switching's digit count (OpenFHE's
        # dnum, SetNumLargeDigits; its default 0 lets OpenFHE choose, 3 for a
        # deep chain). More digits shrink the special modulus P, which is
        # what lets a deep modulus chain fit a security level at a given ring,
        # and enlarge every key-switching key by the same factor.
        digits = scheme_cfg.get("key_switch_digits")
        if digits is not None:
            n = int(str(digits).split()[0])
            if n < 1:
                raise CodegenError(f"scheme key_switch_digits: {n}: at least 1")
            lines.append(f"    parameters.SetNumLargeDigits({n});")
        if self._fideslib:
            # The keys are generated on the host; the server picks its own
            # engine when it imports the context. The FBC variant is the one
            # the linked OpenFHE was built with.
            lines += [
                "    parameters.SetBackend(Backend::CPU);",
                "    parameters.SetReducedNoise(LinkedOpenFheReducedNoise());",
            ]
        lines += [
            "    auto cc = GenCryptoContext(parameters);",
            "    cc->Enable(PKE); cc->Enable(KEYSWITCH);",
            "    cc->Enable(LEVELEDSHE); cc->Enable(ADVANCEDSHE);",
        ]
        if self._fideslib:
            lines.append("    nb_fideslib::set_context(cc);")
        if has_bootstrap:
            lines += [
                "    cc->Enable(FHE);",
                "    cc->EvalBootstrapSetup(_level_budget);",
            ]
        lines += [
            "    auto kp = cc->KeyGen();",
            "    cc->EvalMultKeyGen(kp.secretKey);",
        ]
        if has_bootstrap:
            # The bootstrap rotation keys land in the automorphism key map, so
            # they travel to the server inside rk.bin with the other rotations.
            lines.append("    cc->EvalBootstrapKeyGen(kp.secretKey, "
                         "cc->GetRingDimension() / 2);")
            if self._fideslib:
                # The facade's device engines record the slot count of a
                # bootstrap key; the CPU engine keygen runs on does not, and
                # the server's engine installs a precomputation per recorded
                # count. Record it so cc.bin's sidecar carries it.
                lines.append("    cc->slots_bootstrap.push_back(cc->GetRingDimension() / 2);")
        # Generate rotation key indices from capabilities
        rot_parts = []
        has_rotate = "rotate" in self.requires
        rotate_arg = self.requires_args.get("rotate")
        if has_replicate:
            lines.append("    auto _degrees = std::vector<int>(inst.degrees.begin(), inst.degrees.end());")
            lines.append("    auto rots4reps = DFSSlotReplicator::get_rotation_amounts(_degrees);")
            rot_parts.append("rots4reps")
        if has_running_sums:
            lines.append("    auto shifts_rs = RunningSums::get_shift_amounts("
                         "n_slots(inst), n_cols(inst), RUNNING_SUM_LEVELS);")
            rot_parts.append("shifts_rs")
        # Generate keys for slot rotations requested via rotate(ct, k). When the
        # program also uses replicate/running_sums, those contribute their own
        # specific rotation indices (above) and we don't add the full range.
        # Otherwise (e.g. the `simple` example: bare rotate with a runtime index)
        # we generate the whole index set so any rotate(ct, k) has a key:
        #  - static ring_dim literal -> list indices at compile time;
        #  - ring_dim from the Instance struct -> build them at run time.
        # Limitation: covers positive indices 1..n_slots-1 only; a very large
        # ring makes this many keys, and negative indices aren't covered.
        # Precedence: an explicit rotate(<expr>) always wins and is never
        # merged with the full range; replicate / running_sums contribute
        # their own indices either way (rot_parts above); the full 1..N/2-1
        # range is only the fallback for a bare `rotate` with none of them.
        if has_rotate and rotate_arg is not None:
            # rotate(<expr>): keys for exactly the indices the expression
            # yields (a vec<i32> from shared geometry functions), nothing else.
            rot_src = self._expr_to_cpp(rotate_arg)
            lines.append(f"    auto _rot_src = {rot_src};")
            lines.append("    std::vector<int> _rot_indices(_rot_src.begin(), _rot_src.end());")
            rot_parts.append("_rot_indices")
        elif has_rotate and not has_replicate and not has_running_sums:
            if ring_dim is not None:
                n_slots = int(ring_dim) // 2
                rot_indices = ", ".join(str(i) for i in range(1, n_slots))
                lines.append(f"    std::vector<int> _rot_indices = {{{rot_indices}}};")
                rot_parts.append("_rot_indices")
            elif has_ring_dim_field:
                lines.append("    std::vector<int> _rot_indices;")
                lines.append("    for (int _i = 1; _i < (int)(inst.ring_dim / 2); ++_i) "
                             "_rot_indices.push_back(_i);")
                rot_parts.append("_rot_indices")
        if rot_parts:
            # Use EvalRotateKeyGen when 'rotate' capability is present,
            # EvalAtIndexKeyGen for legacy replicate/running_sums
            keygen_fn = ("EvalRotateKeyGen" if has_rotate or self._fideslib
                         else "EvalAtIndexKeyGen")
            if len(rot_parts) == 1:
                lines.append(f"    cc->{keygen_fn}(kp.secretKey, {rot_parts[0]});")
            else:
                lines.append(f"    std::vector<std::vector<int>> _all_rots = {{{', '.join(rot_parts)}}};")
                lines.append(f"    cc->{keygen_fn}(kp.secretKey, vector_union(_all_rots));")
        if not self._fideslib:
            # The facade has no EvalSum (slot_sum is rejected under it).
            lines.append("    cc->EvalSumKeyGen(kp.secretKey);")
        lines.append("    return kp;")
        lines.append("  }()")
        return "\n".join(lines)

    def _has_enc_type(self, type_ann: ast.TypeExpr | None) -> bool:
        """Check if a type annotation contains enc<...> anywhere."""
        if type_ann is None:
            return False
        if isinstance(type_ann, ast.EncType):
            return True
        if isinstance(type_ann, ast.VecType):
            return self._has_enc_type(type_ann.elem)
        if isinstance(type_ann, ast.TupleType):
            return any(self._has_enc_type(e) for e in type_ann.elements)
        return False

    def _load_wire_name(self, expr):
        """Wire type name for a load(Wire, ...) / load(Wire[i], ...) call."""
        if not (isinstance(expr, ast.CallExpr) and isinstance(expr.func, ast.Ident)
                and expr.func.name in ("load", "load_all")):
            return None
        positional = [a for a in expr.args if not a.name]
        if not positional:
            return None
        te = positional[0].value
        if isinstance(te, ast.Ident):
            return te.name
        if isinstance(te, ast.IndexExpr) and isinstance(te.obj, ast.Ident):
            return te.obj.name
        return None

    def _wire_field_enc_state(self, expr):
        """Encrypted-ness of a FieldAccess through a wire type: the object is
        either a local recorded in _wire_vars or a direct load(Wire,...) call.
        Returns True/False from the wire declaration, or None."""
        if not isinstance(expr, ast.FieldAccess):
            return None
        wire_name = None
        if isinstance(expr.obj, ast.Ident):
            wire_name = self._wire_vars.get(expr.obj.name)
        else:
            wire_name = self._load_wire_name(expr.obj)
        if wire_name is None:
            return None
        wire = self._wire_by_name(wire_name)
        if wire is None:
            return None
        for f in wire.fields:
            if f.name == expr.field_name:
                return self._has_enc_type(f.type_ann)
        return None

    def _call_enc_state(self, fname: str):
        """Encrypted-ness of a call result: builtin registry first, then the
        user function's declared return type. None when unresolvable."""
        if fname in ENCRYPTED_RETURN_FNS:
            return True
        if fname in PLAINTEXT_RETURN_FNS:
            return False
        fn = self._fn_sigs.get(fname)
        if fn is not None and fn.return_type is not None:
            return self._has_enc_type(fn.return_type)
        return None

    def _struct_enc_state(self, expr: ast.Expr | None):
        """Structural-only encrypted-ness: True / False when provable from
        annotations, builtin return kinds, or recorded let-binding flow;
        None when unknown. Never consults the name heuristic — used to
        POPULATE _enc_vars/_plain_vars without amplifying heuristic guesses."""
        if expr is None:
            return None
        if isinstance(expr, (ast.IntLiteral, ast.FloatLiteral,
                             ast.StringLiteral, ast.BoolLiteral)):
            return False
        if isinstance(expr, ast.Ident):
            if expr.name in self._enc_vars:
                return True
            if expr.name in self._plain_vars:
                return False
            if self._current_fn:
                for p in self._current_fn.params:
                    if p.name == expr.name and p.type_ann is not None:
                        return self._has_enc_type(p.type_ann)
            return None
        if isinstance(expr, ast.CallExpr) and isinstance(expr.func, ast.Ident):
            if expr.func.name in ("vec_zeros", "mat_zeros") and expr.type_args:
                return self._has_enc_type(expr.type_args[0])
            return self._call_enc_state(expr.func.name)
        if isinstance(expr, ast.FieldAccess):
            return self._wire_field_enc_state(expr)
        if isinstance(expr, (ast.IndexExpr, ast.MethodCall)):
            return self._struct_enc_state(expr.obj)
        if isinstance(expr, ast.UnaryExpr):
            return self._struct_enc_state(expr.operand)
        if isinstance(expr, ast.BinaryExpr):
            l = self._struct_enc_state(expr.left)
            r = self._struct_enc_state(expr.right)
            if l or r:
                return True
            if l is False and r is False:
                return False
            return None
        if isinstance(expr, ast.PipeExpr):
            if (isinstance(expr.right, ast.CallExpr)
                    and isinstance(expr.right.func, ast.Ident)
                    and expr.right.func.name in ENCRYPTED_RETURN_FNS):
                return True
            return self._struct_enc_state(expr.left)
        return None

    def _record_let_enc_state(self, stmt: ast.LetStmt):
        """Record a let-bound local as encrypted or plaintext when provable —
        an explicit type annotation wins, otherwise structural flow from the
        initializer. Makes later uses of the variable independent of its name."""
        if stmt.tuple_names and len(stmt.tuple_names) > 1:
            # Destructured binding from a user fn with a declared tuple return:
            # record each position's encrypted-ness from the signature.
            if (isinstance(stmt.value, ast.CallExpr)
                    and isinstance(stmt.value.func, ast.Ident)):
                fn = self._fn_sigs.get(stmt.value.func.name)
                rt = fn.return_type if fn is not None else None
                if isinstance(rt, ast.TupleType) and len(rt.elements) == len(stmt.tuple_names):
                    for n, elem_t in zip(stmt.tuple_names, rt.elements):
                        if n == "_":
                            continue
                        if self._has_enc_type(elem_t):
                            self._enc_vars.add(n)
                            self._plain_vars.discard(n)
                        else:
                            self._plain_vars.add(n)
                            self._enc_vars.discard(n)
            return
        # Loaded wire structs: remember the wire type for field resolution.
        wname = self._load_wire_name(stmt.value)
        if wname is not None:
            self._wire_vars[stmt.name] = wname
        if stmt.type_ann is not None:
            state = self._has_enc_type(stmt.type_ann)
        else:
            state = self._struct_enc_state(stmt.value)
        if state is True:
            self._enc_vars.add(stmt.name)
            self._plain_vars.discard(stmt.name)
        elif state is False:
            self._plain_vars.add(stmt.name)
            self._enc_vars.discard(stmt.name)

    def _is_encrypted_expr(self, expr: ast.Expr | None) -> bool:
        """Heuristic: check if an expression is likely encrypted."""
        if expr is None:
            return False
        if isinstance(expr, ast.Ident):
            # Structurally-known locals first — flow beats the name heuristic.
            if expr.name in self._enc_vars:
                return True
            if expr.name in self._plain_vars:
                return False
            sym = self.sa.global_scope.lookup(expr.name)
            if sym and hasattr(sym.type, 'is_encrypted') and sym.type.is_encrypted:
                return True
            # Check current function parameters for enc<T> type annotations
            if self._current_fn:
                for p in self._current_fn.params:
                    if p.name == expr.name and self._has_enc_type(p.type_ann):
                        return True
            # Unresolved names are plaintext. Encrypted-ness is fully
            # structural (annotations, builtin/user-fn return types,
            # let-binding flow, loop elements, closure params, wire fields,
            # destructured tuples); a genuinely-encrypted local the flow
            # cannot reach fails at C++ compile time — annotate it
            # (let x: enc<...> = ...) rather than relying on its name.
            return False
        if isinstance(expr, ast.CallExpr) and isinstance(expr.func, ast.Ident):
            call_state = self._call_enc_state(expr.func.name)
            if call_state is not None:
                return call_state
        if isinstance(expr, ast.FieldAccess):
            wf = self._wire_field_enc_state(expr)
            if wf is not None:
                return wf
        if isinstance(expr, ast.BinaryExpr):
            return (self._is_encrypted_expr(expr.left) or
                    self._is_encrypted_expr(expr.right))
        if isinstance(expr, ast.IndexExpr):
            return self._is_encrypted_expr(expr.obj)
        # Method calls - check the object
        if isinstance(expr, ast.MethodCall):
            return self._is_encrypted_expr(expr.obj)
        # Pipe expressions - check the left side
        if isinstance(expr, ast.PipeExpr):
            # slot_sum, reduce produce encrypted results
            if isinstance(expr.right, ast.CallExpr) and isinstance(expr.right.func, ast.Ident):
                if expr.right.func.name in ("slot_sum",):
                    return True
            return self._is_encrypted_expr(expr.left)
        # Literals and numeric expressions are never encrypted
        if isinstance(expr, (ast.IntLiteral, ast.FloatLiteral,
                             ast.StringLiteral, ast.BoolLiteral)):
            return False
        return False

    # Functions that return std::vector<double> (plaintext vectors) — from
    # the unified registry; user fns resolve via their declared signatures.
    VECTOR_RETURN_FNS = VECTOR_RETURN_FNS

    def _is_vector_expr(self, expr: ast.Expr | None) -> bool:
        """Heuristic: check if an expression produces a std::vector (not a scalar)."""
        if expr is None:
            return False
        if isinstance(expr, ast.CallExpr) and isinstance(expr.func, ast.Ident):
            if expr.func.name in self.VECTOR_RETURN_FNS:
                return True
            fn = self._fn_sigs.get(expr.func.name)
            if fn is not None and fn.return_type is not None:
                return self._type_to_cpp(fn.return_type) == "std::vector<double>"
            return False
        if isinstance(expr, ast.Ident):
            # Check if this variable was assigned from a vector-returning function
            if expr.name in self._local_var_cpp_types:
                return self._local_var_cpp_types[expr.name].startswith("std::vector")
            # or is a plaintext vec<f64> parameter of the function being emitted
            if self._current_fn:
                for p in self._current_fn.params:
                    if p.name == expr.name and p.type_ann is not None:
                        return (not self._has_enc_type(p.type_ann)
                                and self._type_to_cpp(p.type_ann) == "std::vector<double>")
            return False
        if isinstance(expr, ast.ArrayLiteral):
            return True
        return False

    def _infer_expr_cpp_type(self, expr: ast.Expr | None) -> str | None:
        """Try to infer the C++ type of an expression."""
        if expr is None:
            return None
        if isinstance(expr, ast.CastExpr) and expr.target_type:
            return self._type_to_cpp(expr.target_type)
        # 2D column slice matrix[a..b, c] generates an IIFE returning a
        # std::vector — record it so a let-bound column participates in
        # ciphertext-vs-plaintext-vector operator wrapping.
        if isinstance(expr, ast.IndexExpr) and isinstance(expr.obj, ast.SliceExpr):
            return "std::vector<double>"
        if isinstance(expr, ast.CallExpr) and isinstance(expr.func, ast.Ident):
            if expr.func.name in self.VECTOR_RETURN_FNS:
                return "std::vector<double>"
            if expr.func.name == "round":
                return "double"
            # A user function declared `-> vec<T>` (plaintext) yields a
            # std::vector too, so `ct * mask_fn(inst)` wraps the mask in a
            # packed plaintext like a builtin mask would.
            fn = self._fn_sigs.get(expr.func.name)
            if (fn is not None and fn.return_type is not None
                    and not self._has_enc_type(fn.return_type)):
                cpp = self._type_to_cpp(fn.return_type)
                if cpp.startswith("std::vector"):
                    return cpp
        if isinstance(expr, ast.IntLiteral):
            return "int64_t"
        if isinstance(expr, ast.FloatLiteral):
            return "double"
        return None

    # ===== Type mapping =====

    def _type_to_cpp(self, texpr: ast.TypeExpr | None) -> str:
        if texpr is None:
            return "auto"

        if isinstance(texpr, ast.PrimitiveType):
            return CPP_TYPE_MAP.get(texpr.name, texpr.name)

        if isinstance(texpr, ast.NamedType):
            name = texpr.name
            if texpr.sub:
                name += f"::{texpr.sub}"
            fhe_map = {
                "CryptoContext": "CryptoContext<DCRTPoly>",
                "PublicKey": "PublicKey<DCRTPoly>",
                "SecretKey": "PrivateKey<DCRTPoly>",
                "EvalMultKey": "std::shared_ptr<std::map<usint, EvalKey<DCRTPoly>>>",
                "EvalAutomorphismKeys": "std::shared_ptr<std::map<usint, EvalKey<DCRTPoly>>>",
                "KeyBundle": "KeyPair<DCRTPoly>",
                "Plaintext": "Plaintext",
            }
            return fhe_map.get(name, name)

        if isinstance(texpr, ast.EncType):
            if self._plain_mode:
                return "std::vector<double>"
            return "Ciphertext<DCRTPoly>"

        if isinstance(texpr, ast.VecType):
            elem = self._type_to_cpp(texpr.elem)
            return f"std::vector<{elem}>"

        if isinstance(texpr, ast.MatType):
            elem = self._type_to_cpp(texpr.elem)
            return f"std::vector<std::vector<{elem}>>"

        if isinstance(texpr, ast.TupleType):
            elems = ", ".join(self._type_to_cpp(e) for e in texpr.elements)
            return f"std::pair<{elems}>" if len(texpr.elements) == 2 else f"std::tuple<{elems}>"

        if isinstance(texpr, ast.FnType):
            ret = self._type_to_cpp(texpr.return_type)
            params = ", ".join(self._type_to_cpp(p) for p in texpr.param_types)
            return f"std::function<{ret}({params})>"

        return "auto"


def generate(program: ast.Program, analyzer: SemanticAnalyzer,
             backend: str = "openfhe", params: list | None = None) -> dict[str, str]:
    """Convenience function to generate all C++ files. `params`: the
    compile-time overrides params.apply_overrides already applied to the
    program, recorded in the output (nb_params.json, nb_shared.h, the
    @hardware cache parameters)."""
    gen = CodeGenerator(program, analyzer, backend=backend)
    gen.params = list(params or [])
    return gen.generate_all()
