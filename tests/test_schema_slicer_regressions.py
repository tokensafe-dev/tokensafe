"""Regression tests for SchemaSlicer detection, pg_dump SQL slicing, the OpenAPI
$ref closure, and tab-indented GDScript skeletons."""

import json
import os
import shutil
import tempfile
import unittest

from tokensafe.schema_slicer import SchemaSlicer
from tokensafe import schema_slicer as schema_slicer_mod
from tokensafe.skeletonizer import Skeletonizer


PG_DUMP = r"""--
-- PostgreSQL database dump
--

\restrict AbCdEf123

-- Dumped from database version 16.2
-- Dumped by pg_dump version 16.2

SET statement_timeout = 0;
SET lock_timeout = 0;
SET client_encoding = 'UTF8';
SET standard_conforming_strings = on;
SELECT pg_catalog.set_config('search_path', '', false);
SET check_function_bodies = false;

--
-- Name: mood; Type: TYPE; Schema: public; Owner: app
--

CREATE TYPE public.mood AS ENUM (
    'sad',
    'ok',
    'happy'
);


ALTER TYPE public.mood OWNER TO app;

--
-- Name: touch_updated_at(); Type: FUNCTION; Schema: public; Owner: app
--

CREATE FUNCTION public.touch_updated_at() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
BEGIN
    NEW.updated_at := now();
    RAISE NOTICE 'touched; really';
    RETURN NEW;
END;
$$;


ALTER FUNCTION public.touch_updated_at() OWNER TO app;

CREATE FUNCTION public.tagged() RETURNS text
    LANGUAGE sql
    AS $body$ SELECT 'a;b'; SELECT $q$x;y$q$; $body$;

SET default_tablespace = '';

SET default_table_access_method = heap;

--
-- Name: orgs; Type: TABLE; Schema: public; Owner: app
--

CREATE TABLE public.orgs (
    id integer NOT NULL,
    name text NOT NULL
);


ALTER TABLE public.orgs OWNER TO app;

--
-- Name: users; Type: TABLE; Schema: public; Owner: app
--

CREATE TABLE public.users (
    id integer NOT NULL,
    org_id integer,
    email text NOT NULL,
    feeling public.mood DEFAULT 'ok'::public.mood,
    bio text DEFAULT 'semi;colon',
    updated_at timestamp with time zone
);


ALTER TABLE public.users OWNER TO app;

COMMENT ON TABLE public.users IS 'Application users; one per login';

--
-- Name: users_id_seq; Type: SEQUENCE; Schema: public; Owner: app
--

CREATE SEQUENCE public.users_id_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;


ALTER SEQUENCE public.users_id_seq OWNER TO app;

ALTER SEQUENCE public.users_id_seq OWNED BY public.users.id;

CREATE TABLE "public"."AuditLog" (
    id bigint NOT NULL,
    payload jsonb
);

CREATE TABLE public.user_sessions (
    id integer NOT NULL,
    user_id integer
);

ALTER TABLE ONLY public.users ALTER COLUMN id SET DEFAULT nextval('public.users_id_seq'::regclass);

--
-- Data for Name: users; Type: TABLE DATA; Schema: public; Owner: app
--

COPY public.users (id, org_id, email, feeling, bio, updated_at) FROM stdin;
1	1	a@example.com	ok	CREATE TABLE fake (x int); DROP TABLE users;	\N
2	1	b@example.com	happy	it's $$ not a quote	\N
\.


COPY public.orgs (id, name) FROM stdin;
\.


--
-- Name: users users_pkey; Type: CONSTRAINT; Schema: public; Owner: app
--

ALTER TABLE ONLY public.users
    ADD CONSTRAINT users_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.orgs
    ADD CONSTRAINT orgs_pkey PRIMARY KEY (id);

CREATE UNIQUE INDEX users_email_idx ON public.users USING btree (email);

CREATE INDEX user_sessions_user_idx ON public.user_sessions USING btree (user_id);

CREATE TRIGGER users_touch BEFORE UPDATE ON public.users FOR EACH ROW EXECUTE FUNCTION public.touch_updated_at();

ALTER TABLE ONLY public.users
    ADD CONSTRAINT users_org_id_fkey FOREIGN KEY (org_id) REFERENCES public.orgs(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.user_sessions
    ADD CONSTRAINT user_sessions_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id);

--
-- PostgreSQL database dump complete
--

\unrestrict AbCdEf123
"""


GD_SPACES = """extends CharacterBody2D
class_name Player

signal died(reason: String)
@export var speed: float = 300.0
@export_range(0, 100) var health: int = 100
const GRAVITY = 980

func _ready() -> void:
    print("ready")
    if speed > 1.0:
        speed = 100.0

static func make(a: int,
        b: int) -> Player:
    var p = Player.new()
    return p

func take_damage(amount: int) -> void:
    health -= amount
    if health <= 0:
        died.emit("dead")

class Stats:
    var armor = 1
    func absorb(x: int) -> int:
        return x - armor
"""


class _CacheIsolation(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self._orig_data_dir = os.environ.get("TOKENSAFE_DATA_DIR")
        os.environ["TOKENSAFE_DATA_DIR"] = os.path.join(self.dir, "_data")
        SchemaSlicer.clear_memory_cache()

    def tearDown(self):
        SchemaSlicer.clear_memory_cache()
        if self._orig_data_dir is None:
            os.environ.pop("TOKENSAFE_DATA_DIR", None)
        else:
            os.environ["TOKENSAFE_DATA_DIR"] = self._orig_data_dir
        shutil.rmtree(self.dir, ignore_errors=True)

    def _write(self, name, text):
        p = os.path.join(self.dir, name)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        return p


class TestOpenApiDetection(_CacheIsolation):
    def test_ordinary_json_configs_are_not_schemas(self):
        configs = {
            "tsconfig.json": {"compilerOptions": {"baseUrl": ".", "paths": {"@/*": ["src/*"]}}},
            "package.json": {"name": "x", "scripts": {"openapi": "openapi-generator-cli generate"},
                             "dependencies": {"swagger-ui": "^5.0.0"}},
            ".eslintrc.json": {"extends": ["eslint:recommended"], "rules": {}},
            "composer.json": {"name": "a/b", "autoload": {"psr-4": {"App\\": "src/"}}},
            "nested.json": {"docs": {"openapi": "3.0.0", "paths": {}}},
        }
        for name, doc in configs.items():
            p = self._write(name, json.dumps(doc))
            self.assertIsNone(SchemaSlicer.detect(p), name)

    def test_real_specs_detected_even_when_version_key_is_late(self):
        oas3 = {"components": {"schemas": {f"S{i}": {"type": "string", "description": "x" * 50}
                                           for i in range(200)}},
                "info": {"title": "t"}, "openapi": "3.1.0", "paths": {}}
        self.assertEqual(SchemaSlicer.detect(self._write("api.json", json.dumps(oas3))), "openapi")
        sw2 = {"swagger": "2.0", "definitions": {"A": {"type": "object"}}}
        self.assertEqual(SchemaSlicer.detect(self._write("sw.json", json.dumps(sw2))), "openapi")

    def test_yaml_requires_top_level_markers(self):
        compose = "services:\n  swagger:\n    image: swaggerapi/swagger-ui\n    openapi: 3\npaths:\n  - x\n"
        self.assertIsNone(SchemaSlicer.detect(self._write("docker-compose.yml", compose)))
        only_version = "openapi: 3.0.0\ninfo:\n  title: t\n"
        self.assertIsNone(SchemaSlicer.detect(self._write("partial.yaml", only_version)))
        spec = "openapi: '3.0.0'\ninfo:\n  title: t\ncomponents:\n  schemas: {}\n"
        self.assertEqual(SchemaSlicer.detect(self._write("spec.yaml", spec)), "openapi")


class TestPgDumpSlice(_CacheIsolation):
    def setUp(self):
        super().setUp()
        self.path = self._write("dump.sql", PG_DUMP)

    def test_statement_splitter_respects_dollar_quotes_and_copy_data(self):
        stmts = list(SchemaSlicer._iter_sql_statements(PG_DUMP))
        fn = [s for s in stmts if s.startswith("CREATE FUNCTION public.touch_updated_at")]
        self.assertEqual(len(fn), 1)
        self.assertIn("RETURN NEW;", fn[0])
        self.assertTrue(fn[0].rstrip().endswith("$$"))
        tagged = [s for s in stmts if s.startswith("CREATE FUNCTION public.tagged")]
        self.assertEqual(len(tagged), 1)
        self.assertIn("$q$x;y$q$", tagged[0])
        self.assertFalse(any("fake" in s or "DROP TABLE" in s for s in stmts))
        self.assertFalse(any(s.startswith("--") for s in stmts))
        self.assertTrue(any(s.startswith("CREATE TABLE public.users (") for s in stmts))

    def test_overview_lists_every_table(self):
        overview, info = SchemaSlicer.slice_file(self.path, "")
        self.assertEqual(info["mode"], "overview")
        self.assertEqual(info["tables"], ["public.orgs", "public.users", "public.AuditLog", "public.user_sessions"])
        self.assertNotIn("a@example.com", overview)

    def test_table_slice_by_plain_qualified_and_quoted_name(self):
        for target in ("users", "public.users", '"public"."users"', "USERS"):
            SchemaSlicer.clear_memory_cache()
            sliced, info = SchemaSlicer.slice_file(self.path, target)
            self.assertEqual(info["mode"], "ddl", target)
            self.assertIn("CREATE TABLE public.users (", sliced, target)
            self.assertIn("bio text DEFAULT 'semi;colon'", sliced)
            # the table's own indexes, constraints, trigger, owned sequence and comment
            self.assertIn("ADD CONSTRAINT users_pkey PRIMARY KEY (id)", sliced)
            self.assertIn("users_org_id_fkey", sliced)
            self.assertIn("CREATE UNIQUE INDEX users_email_idx", sliced)
            self.assertIn("CREATE TRIGGER users_touch", sliced)
            self.assertIn("CREATE SEQUENCE public.users_id_seq", sliced)
            self.assertIn("SET DEFAULT nextval", sliced)
            self.assertIn("COMMENT ON TABLE public.users", sliced)
            # 1-hop: enum type in a column, FK target table
            self.assertIn("CREATE TYPE public.mood AS ENUM", sliced)
            self.assertIn("CREATE TABLE public.orgs (", sliced)
            # not other tables' definitions, no data, no SET / OWNER noise
            self.assertNotIn("user_sessions_user_idx", sliced)
            self.assertNotIn("CREATE TABLE public.user_sessions", sliced)
            self.assertNotIn("orgs_pkey", sliced)
            self.assertNotIn("a@example.com", sliced)
            self.assertNotIn("statement_timeout", sliced)
            self.assertNotIn("OWNER TO", sliced)

    def test_quoted_mixed_case_table(self):
        for target in ("AuditLog", '"AuditLog"', "public.auditlog"):
            SchemaSlicer.clear_memory_cache()
            sliced, info = SchemaSlicer.slice_file(self.path, target)
            self.assertEqual(info["mode"], "ddl", target)
            self.assertIn('CREATE TABLE "public"."AuditLog"', sliced)
            self.assertNotIn("public.users (", sliced)

    def test_similar_names_do_not_bleed(self):
        sliced, _ = SchemaSlicer.slice_file(self.path, "user_sessions")
        self.assertIn("CREATE TABLE public.user_sessions", sliced)
        self.assertIn("user_sessions_user_idx", sliced)
        self.assertNotIn("users_email_idx", sliced)

    def test_function_and_type_targets(self):
        sliced, info = SchemaSlicer.slice_file(self.path, "touch_updated_at")
        self.assertIn("RAISE NOTICE 'touched; really';", sliced)
        sliced, info = SchemaSlicer.slice_file(self.path, "mood")
        self.assertIn("'happy'", sliced)

    def test_existing_plain_sql_migration_still_works(self):
        p = self._write("m.sql", "CREATE TABLE users (id INTEGER PRIMARY KEY);\n"
                                  "CREATE TABLE logs (id INTEGER);\nINSERT INTO logs VALUES (1, 'a;b');\n")
        sliced, info = SchemaSlicer.slice_file(p, "users")
        self.assertIn("CREATE TABLE users", sliced)
        self.assertNotIn("logs", sliced)


class TestOpenApiRefClosure(_CacheIsolation):
    CHAIN = 25  # far beyond the old depth/size limit of 3/15

    def _json_spec(self):
        schemas = {}
        for i in range(self.CHAIN):
            nxt = {"$ref": f"#/components/schemas/Level{i + 1}"} if i + 1 < self.CHAIN else {"type": "string"}
            schemas[f"Level{i}"] = {"type": "object", "properties": {"child": {"type": "array", "items": nxt}}}
        schemas["Node"] = {"type": "object", "properties": {"next": {"$ref": "#/components/schemas/Node"},
                                                            "peer": {"$ref": "#/components/schemas/Peer"}}}
        schemas["Peer"] = {"type": "object", "properties": {"back": {"$ref": "#/components/schemas/Node"}}}
        schemas["Unused"] = {"type": "string"}
        return {
            "openapi": "3.0.3",
            "info": {"title": "t"},
            "paths": {"/deep": {"get": {"responses": {"200": {"$ref": "#/components/responses/DeepOk"}}}}},
            "components": {
                "responses": {"DeepOk": {"description": "ok", "content": {"application/json": {
                    "schema": {"$ref": "#/components/schemas/Level0"}}}}},
                "schemas": schemas,
            },
        }

    def test_json_closure_is_transitive_and_cycle_safe(self):
        p = self._write("openapi.json", json.dumps(self._json_spec()))
        sliced, info = SchemaSlicer.slice_file(p, "/deep")
        self.assertEqual(info["mode"], "path")
        for i in range(self.CHAIN):
            self.assertIn(f"Level{i}", info["refs"])
        self.assertIn("responses/DeepOk", info["refs"])
        self.assertNotIn("Unused", sliced)
        self.assertNotIn("truncated", info)

        sliced, info = SchemaSlicer.slice_file(p, "Node")
        self.assertEqual(info["mode"], "schema")
        self.assertEqual(info["refs"], ["Peer"])

    def test_json_closure_safety_cap(self):
        orig = schema_slicer_mod._MAX_REF_CLOSURE
        schema_slicer_mod._MAX_REF_CLOSURE = 5
        try:
            p = self._write("openapi.json", json.dumps(self._json_spec()))
            _, info = SchemaSlicer.slice_file(p, "/deep get")
            self.assertEqual(info["mode"], "operation")
            self.assertTrue(info.get("truncated"))
            self.assertEqual(len(info["refs"]), 5)
        finally:
            schema_slicer_mod._MAX_REF_CLOSURE = orig

    def _yaml_spec(self):
        lines = ["openapi: 3.0.3", "info:", "  title: t", "paths:",
                 "  /deep:", "    get:", "      responses:", "        '200':",
                 "          description: ok", "          content:", "            application/json:",
                 "              schema:", "                $ref: '#/components/schemas/Level0'",
                 "  /other:", "    post:", "      summary: other",
                 "components:", "  schemas:"]
        for i in range(self.CHAIN):
            lines += [f"    Level{i}:", "      type: object", "      properties:", "        child:"]
            if i + 1 < self.CHAIN:
                lines.append(f'          $ref: "#/components/schemas/Level{i + 1}"')
            else:
                lines.append("          type: string")
        lines += ["    Node:", "      type: object", "      properties:",
                  "        next: {$ref: '#/components/schemas/Node'}",
                  "        peer:", "          $ref: '#/components/schemas/Peer'",
                  "    Peer:", "      properties:", "        back:", "          $ref: '#/components/schemas/Node'",
                  "    Unused:", "      type: string"]
        return "\n".join(lines) + "\n"

    def test_yaml_closure_matches_json_behaviour(self):
        p = self._write("openapi.yaml", self._yaml_spec())
        self.assertEqual(SchemaSlicer.detect(p), "openapi")
        sliced, info = SchemaSlicer.slice_file(p, "/deep")
        self.assertEqual(info["mode"], "path")
        self.assertEqual(info["refs"], [f"Level{i}" for i in range(self.CHAIN)])
        self.assertIn(f"Level{self.CHAIN - 1}:", sliced)
        self.assertNotIn("Unused", sliced)
        self.assertNotIn("/other", sliced)

        sliced, info = SchemaSlicer.slice_file(p, "Node")
        self.assertEqual(info["mode"], "schema")
        self.assertEqual(info["refs"], ["Peer"])

        sliced, info = SchemaSlicer.slice_file(p, "/other post")
        self.assertEqual(info["mode"], "operation")
        self.assertIn("summary: other", sliced)

        overview, info = SchemaSlicer.slice_file(p, "")
        self.assertEqual(info["mode"], "overview")
        self.assertIn("GET /deep", overview)
        self.assertIn("Level0", overview)


class TestSchemaCacheVersioning(_CacheIsolation):
    def test_cache_key_carries_slicer_version(self):
        p = self._write("m.sql", "CREATE TABLE users (id int);\n")
        SchemaSlicer.slice_file(p, "users")
        keys = list(SchemaSlicer._mem_cache.keys())
        self.assertTrue(keys and all(k.startswith(f"v{schema_slicer_mod._SLICER_VERSION}::") for k in keys), keys)

    def test_version_bump_bypasses_persistent_cache(self):
        p = self._write("m.sql", "CREATE TABLE users (id int);\n")
        _, first = SchemaSlicer.slice_file(p, "users")
        self.assertEqual(first["source"], "parsed_live")
        SchemaSlicer.clear_memory_cache()
        _, second = SchemaSlicer.slice_file(p, "users")
        self.assertEqual(second["source"], "L2_sqlite")
        orig = schema_slicer_mod._SLICER_VERSION
        schema_slicer_mod._SLICER_VERSION = orig + "-test"
        try:
            SchemaSlicer.clear_memory_cache()
            _, third = SchemaSlicer.slice_file(p, "users")
            self.assertEqual(third["source"], "parsed_live")
        finally:
            schema_slicer_mod._SLICER_VERSION = orig


class TestGdscriptTabs(unittest.TestCase):
    def test_tab_indented_matches_space_indented(self):
        tabbed = GD_SPACES.replace("    ", "\t")
        spaced_out = Skeletonizer.skeletonize_code(GD_SPACES, ".gd")
        tabbed_out = Skeletonizer.skeletonize_code(tabbed, ".gd")
        self.assertEqual(tabbed_out.replace("\t", "    "), spaced_out)
        for line in ("extends CharacterBody2D", "signal died(reason: String)",
                     "@export_range(0, 100) var health: int = 100", "func take_damage(amount: int) -> void:",
                     "\tfunc absorb(x: int) -> int:", "\tvar armor = 1", "\t\tb: int) -> Player:"):
            self.assertIn(line, tabbed_out)
        for body in ('print("ready")', "speed = 100.0", "health -= amount", "Player.new()", "return x - armor"):
            self.assertNotIn(body, tabbed_out)
        self.assertEqual(tabbed_out.count("# ..."), 4)
        self.assertIn("\n\t# ...", tabbed_out)
        self.assertIn("\n\t\t# ...", tabbed_out)

    def test_tab_keep_symbols_keeps_whole_body(self):
        tabbed = GD_SPACES.replace("    ", "\t")
        out = Skeletonizer.skeletonize_code(tabbed, ".gd", keep_symbols={"take_damage", "Stats.absorb"})
        self.assertIn("\thealth -= amount\n\tif health <= 0:\n\t\tdied.emit(\"dead\")", out)
        self.assertIn("\t\treturn x - armor", out)
        self.assertNotIn('print("ready")', out)

    def test_keep_whole_inner_class(self):
        out = Skeletonizer.skeletonize_code(GD_SPACES.replace("    ", "\t"), ".gd", keep_symbols={"Stats"})
        self.assertIn("\t\treturn x - armor", out)
        self.assertNotIn("health -= amount", out)

    def test_mixed_tabs_and_spaces_consistent_per_block(self):
        code = ("func a():\n\tvar x = 1\n\tif x:\n\t    x = 2\n"
                "func b():\n    return 3\n")
        out = Skeletonizer.skeletonize_code(code, ".gd")
        self.assertEqual(out, "func a():\n\t# ...\nfunc b():\n    # ...")
        kept = Skeletonizer.skeletonize_code(code, ".gd", keep_symbols={"a"})
        self.assertIn("\tif x:\n\t    x = 2", kept)


class TestSkeletonCacheVersion(unittest.TestCase):
    def test_parser_change_invalidates_cached_skeleton(self):
        import tempfile
        from unittest.mock import patch
        Sk = Skeletonizer
        with tempfile.TemporaryDirectory() as tmp:
            src_path = os.path.join(tmp, "big.py")
            with open(src_path, "w", encoding="utf-8") as fh:
                body = "".join(f"    v{j} = {j} * x\n" for j in range(12))
                fh.write("".join(f"def f{i}(x):\n{body}    return x\n\n" for i in range(40)))
            with patch.object(Sk, "CACHE_DIR", os.path.join(tmp, "cache")):
                with patch.object(Sk, "_CODE_VERSION", "old"):
                    path, _, _ = Sk.get_skeleton_file(src_path)
                    self.assertIsNotNone(path)
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write("STALE")
                with patch.object(Sk, "_CODE_VERSION", "old"):
                    Sk.get_skeleton_file(src_path)
                    with open(path, encoding="utf-8") as fh:
                        self.assertEqual(fh.read(), "STALE")
                with patch.object(Sk, "_CODE_VERSION", "new"):
                    Sk.get_skeleton_file(src_path)
                    with open(path, encoding="utf-8") as fh:
                        self.assertNotEqual(fh.read(), "STALE")


if __name__ == "__main__":
    unittest.main()
