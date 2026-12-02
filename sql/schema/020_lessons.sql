BEGIN;

CREATE TABLE lessons (
    id UUID PRIMARY KEY,
    title TEXT NOT NULL CHECK (btrim(title) <> ''),
    topic TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    lesson_date DATE NOT NULL,
    start_time TIME NOT NULL,
    end_time TIME NOT NULL CHECK (end_time > start_time),
    teacher_id BIGINT REFERENCES attendance_instructors(id) ON DELETE SET NULL,
    tutor_id BIGINT REFERENCES attendance_instructors(id) ON DELETE SET NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE lesson_targets (
    lesson_id UUID NOT NULL REFERENCES lessons(id) ON DELETE CASCADE,
    course_id BIGINT NOT NULL,
    course_label TEXT NOT NULL,
    calendar_id TEXT NOT NULL,
    classroom_id TEXT NOT NULL,
    position INTEGER CHECK (position >= 0),
    event_id TEXT,
    topic_id TEXT,
    material_id TEXT,
    material_hash TEXT,
    pending_material_id TEXT,
    pending_material_hash TEXT,
    PRIMARY KEY (lesson_id, course_id),
    UNIQUE (lesson_id, position)
);

CREATE TABLE lesson_attachments (
    lesson_id UUID NOT NULL REFERENCES lessons(id) ON DELETE CASCADE,
    drive_id TEXT NOT NULL,
    name TEXT NOT NULL,
    PRIMARY KEY (lesson_id, drive_id)
);

CREATE TABLE lessons_google_grants (
    email TEXT PRIMARY KEY,
    encrypted_token TEXT NOT NULL,
    scopes TEXT NOT NULL
);

ALTER TABLE lessons OWNER TO rebekko_app;
ALTER TABLE lesson_targets OWNER TO rebekko_app;
ALTER TABLE lesson_attachments OWNER TO rebekko_app;
ALTER TABLE lessons_google_grants OWNER TO rebekko_app;

COMMIT;
