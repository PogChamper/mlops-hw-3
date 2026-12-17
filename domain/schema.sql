create table if not exists spaces (
    space text primary key,
    created_at timestamptz not null default now()
);

create table if not exists identities (
    space text not null references spaces,
    user_id text not null,
    tenant_id text not null,
    primary key (space, user_id)
);

create table if not exists tokens (
    token_sha256 text primary key,
    space text not null,
    user_id text not null,
    foreign key (space, user_id) references identities
);

create table if not exists accounts (
    space text not null references spaces,
    tenant_id text not null,
    name text not null,
    plan text not null,
    region text not null,
    storage_used_gib integer not null,
    storage_limit_gib integer not null,
    primary key (space, tenant_id)
);

create table if not exists service_statuses (
    space text not null references spaces,
    service_id text not null,
    region text not null,
    status text not null,
    incident_id text,
    description text not null,
    primary key (space, service_id, region)
);

create sequence if not exists ticket_seq start 1000;

create table if not exists tickets (
    space text not null references spaces,
    ticket_id text not null,
    user_id text not null,
    tenant_id text not null,
    service_id text not null,
    subject text not null,
    description text not null,
    priority text not null,
    status text not null,
    created_at timestamptz not null default now(),
    primary key (space, ticket_id)
);

create table if not exists idempotency (
    space text not null,
    user_id text not null,
    key text not null,
    body_sha256 text not null,
    ticket_id text,
    created_at timestamptz not null default now(),
    primary key (space, user_id, key)
);

create table if not exists faults (
    space text not null,
    kind text not null,
    remaining integer not null,
    primary key (space, kind)
);
