-- Source texts of indexed chunks; chunk payloads point here by (document_id, version) and offsets.
create table if not exists documents (
    document_id text not null,
    version integer not null,
    title text not null,
    text text not null,
    source_kind text not null,
    sha256 text not null,
    indexed_at timestamptz not null default now(),
    primary key (document_id, version)
);

create table if not exists conversations (
    id uuid primary key,
    space text not null,
    user_id text not null,
    created_at timestamptz not null default now()
);

-- One row per user request: state, config version and measurements. llm_calls and tool_calls hang off it.
create table if not exists requests (
    id uuid primary key,
    conversation_id uuid not null references conversations,
    space text not null,
    user_id text not null,
    status text not null,
    stop_reason text,
    error text,
    config_version text not null,
    context_meta jsonb,
    partial_text text,
    created_at timestamptz not null default now(),
    finished_at timestamptz,
    ttft_ms double precision,
    duration_ms double precision,
    llm_calls integer not null default 0,
    llm_retries integer not null default 0,
    tool_calls integer not null default 0,
    input_tokens integer not null default 0,
    output_tokens integer not null default 0
);
-- A second request while one is running in the same conversation gets 409.
create unique index if not exists requests_one_running on requests (conversation_id) where status = 'running';

create table if not exists messages (
    id bigserial primary key,
    conversation_id uuid not null references conversations,
    request_id uuid not null references requests,
    role text not null,
    content text not null,
    sources jsonb,
    created_at timestamptz not null default now()
);

create table if not exists memories (
    id uuid primary key,
    space text not null,
    user_id text not null,
    key text not null,
    value text not null,
    version integer not null,
    deleted boolean not null default false,
    updated_at timestamptz not null default now(),
    unique (space, user_id, key)
);

create table if not exists proposals (
    id uuid primary key,
    space text not null,
    user_id text not null,
    conversation_id uuid not null references conversations,
    request_id uuid not null references requests,
    content jsonb not null,
    content_sha256 text not null,
    status text not null,
    ticket_id text,
    created_at timestamptz not null default now()
);

create table if not exists action_keys (
    space text not null,
    user_id text not null,
    key text not null,
    proposal_id uuid not null references proposals,
    status text not null,
    ticket jsonb,
    attempts jsonb not null default '[]',
    created_at timestamptz not null default now(),
    primary key (space, user_id, key)
);

create table if not exists llm_calls (
    id bigserial primary key,
    request_id uuid not null references requests,
    step integer not null,
    model text not null,
    prompt_version text not null,
    params jsonb not null,
    status text not null,
    error text,
    input_tokens integer,
    output_tokens integer,
    usage_source text,
    ttft_ms double precision,
    duration_ms double precision,
    context jsonb not null,
    output text,
    tool_calls jsonb,
    created_at timestamptz not null default now()
);

create table if not exists tool_calls (
    id bigserial primary key,
    request_id uuid not null references requests,
    step integer not null,
    name text not null,
    args jsonb,
    status text not null,
    error text,
    result jsonb,
    duration_ms double precision,
    created_at timestamptz not null default now()
);

create table if not exists space_faults (
    space text not null,
    kind text not null,
    primary key (space, kind)
);
