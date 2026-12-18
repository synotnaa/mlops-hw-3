CREATE EXTENSION IF NOT EXISTS vector;
CREATE TABLE IF NOT EXISTS chunks(
 corpus text, doc text, version int, part int, scope text, tenant text,
 kind text, body text, embedding vector(2048), PRIMARY KEY(corpus,doc,version,part));
CREATE TABLE IF NOT EXISTS facts(
 ns text, owner_id text, k text, value text, version int, deleted boolean,
 PRIMARY KEY(ns,owner_id,k));
CREATE TABLE IF NOT EXISTS vectors(
 ns text, owner_id text, k text, version int, embedding vector(2048),
 PRIMARY KEY(ns,owner_id,k));
CREATE TABLE IF NOT EXISTS tickets(
 ns text, pid text, body jsonb, PRIMARY KEY(ns,pid));
CREATE TABLE IF NOT EXISTS proposals(
 ns text, owner_id text, chat text, pid text PRIMARY KEY, body jsonb, active boolean);
CREATE TABLE IF NOT EXISTS requests(
 ns text, owner_id text, chat text, idem text, fingerprint text,
 rid text PRIMARY KEY, state text, started timestamptz DEFAULT now(), trace jsonb,
 UNIQUE(ns,owner_id,idem));
CREATE TABLE IF NOT EXISTS messages(
 ns text, owner_id text, chat text, seq bigserial PRIMARY KEY, question text, answer text);

ALTER TABLE messages ADD COLUMN IF NOT EXISTS revision bigint DEFAULT 0;
