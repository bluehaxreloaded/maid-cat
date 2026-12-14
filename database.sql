-- Tables maid-cat keeps in the shared bots database (soap-cat's donors table lives here too).
-- maid-cat creates any that are missing when it starts, so this never needs running by hand.
-- Every DATETIME is UTC. Keep semicolons out of comments, the bot splits this file on them.

-- Everyone who has had a SOAP or NNID transfer, or has been restricted
CREATE TABLE IF NOT EXISTS users (
    user_id BIGINT UNSIGNED PRIMARY KEY,
    username VARCHAR(64) NOT NULL,
    display_name VARCHAR(64) NULL,
    roles VARCHAR(1024) NULL COMMENT 'their Discord role names, comma separated, as of updated_at',
    in_server TINYINT(1) NOT NULL DEFAULT 1,
    soap_count INT UNSIGNED NOT NULL DEFAULT 0,
    nnid_count INT UNSIGNED NOT NULL DEFAULT 0,
    first_transfer_at DATETIME NULL,
    last_transfer_at DATETIME NULL,
    restriction ENUM('none', 'temporary', 'permanent') NOT NULL DEFAULT 'none',
    restricted_until DATETIME NULL COMMENT 'when a temporary restriction ends',
    first_seen_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

-- Every completed SOAP and NNID transfer
CREATE TABLE IF NOT EXISTS transfers (
    id INT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    user_id BIGINT UNSIGNED NOT NULL,
    kind ENUM('SOAP', 'NNID') NOT NULL,
    outcome ENUM('transfer', 'lottery') NOT NULL DEFAULT 'transfer' COMMENT 'lottery is a SOAP that needed no system transfer',
    method ENUM('automatic', 'manual') NOT NULL COMMENT 'automatic is done by soap-cat, manual by a Soaper',
    serial VARCHAR(16) NULL,
    serial_base VARCHAR(16) NULL COMMENT 'serial without the check digit, so the 8 and 9 digit forms match',
    donor VARCHAR(24) NULL COMMENT 'donors.name used for the system transfer',
    soaper_id BIGINT UNSIGNED NULL COMMENT 'the Soaper who approved, ran or finished it',
    channel_id BIGINT UNSIGNED NULL,
    completed_at DATETIME NOT NULL,
    source ENUM('live', 'import') NOT NULL DEFAULT 'live' COMMENT 'import is read back from old Discord logs',
    message_id BIGINT UNSIGNED NULL COMMENT 'the Discord message it was recorded from, so nothing is counted twice',
    UNIQUE KEY uniq_message (message_id),
    KEY idx_user (user_id),
    KEY idx_serial (serial_base),
    KEY idx_soaper (soaper_id),
    KEY idx_completed (completed_at)
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

-- Everyone who has done SOAPs or NNID transfers as a Soaper, with their counts
CREATE TABLE IF NOT EXISTS soapers (
    user_id BIGINT UNSIGNED PRIMARY KEY,
    username VARCHAR(64) NOT NULL,
    display_name VARCHAR(64) NULL,
    is_soaper TINYINT(1) NOT NULL DEFAULT 0 COMMENT 'has the Soaper role or higher right now',
    soap_count INT UNSIGNED NOT NULL DEFAULT 0,
    nnid_count INT UNSIGNED NOT NULL DEFAULT 0,
    first_soap_at DATETIME NULL,
    last_soap_at DATETIME NULL,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

-- Every restriction, current and past. expires_at is NULL for a permanent one, ended_at is NULL while it's active.
CREATE TABLE IF NOT EXISTS restrictions (
    id INT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    user_id BIGINT UNSIGNED NOT NULL,
    moderator_id BIGINT UNSIGNED NULL,
    reason VARCHAR(512) NULL,
    created_at DATETIME NOT NULL,
    expires_at DATETIME NULL,
    ended_at DATETIME NULL,
    ended_by BIGINT UNSIGNED NULL COMMENT 'NULL with ended_at set means it expired or was ended outside the bot',
    end_reason VARCHAR(64) NULL,
    source ENUM('live', 'import') NOT NULL DEFAULT 'live',
    message_id BIGINT UNSIGNED NULL,
    UNIQUE KEY uniq_message (message_id),
    KEY idx_user (user_id),
    KEY idx_active (ended_at, expires_at)
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

-- SOAP and NNID channels: open, manual, archived (CYA) and deleted
CREATE TABLE IF NOT EXISTS channels (
    channel_id BIGINT UNSIGNED PRIMARY KEY,
    user_id BIGINT UNSIGNED NULL COMMENT 'the helpee',
    kind ENUM('SOAP', 'NNID') NOT NULL,
    name VARCHAR(100) NOT NULL,
    status ENUM('open', 'manual', 'archived', 'deleted') NOT NULL DEFAULT 'open',
    serial VARCHAR(16) NULL COMMENT 'serial the helpee entered',
    exefs_serial VARCHAR(16) NULL COMMENT 'serial inside their essential.exefs',
    essential_filename VARCHAR(255) NULL COMMENT 'name of the essential.exefs they uploaded',
    essential_uploaded_at DATETIME NULL,
    pair_code CHAR(4) NULL COMMENT 'Bluehax Transporter pair code from .nocomputer, its upload is essential_<pair_code>.exefs',
    pair_code_at DATETIME NULL,
    soaper_id BIGINT UNSIGNED NULL COMMENT 'last Soaper who approved or ran the SOAP',
    donor VARCHAR(24) NULL COMMENT 'donor used, written by soap-cat',
    completed_at DATETIME NULL,
    case_notes TEXT NULL,
    created_at DATETIME NOT NULL,
    archived_at DATETIME NULL,
    delete_at DATETIME NULL COMMENT 'when an archived channel is scheduled for deletion',
    deleted_at DATETIME NULL,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    KEY idx_user (user_id),
    KEY idx_status (status)
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

-- How many SOAPs one person can get in a rolling period, set by Staff with .soaplimit
CREATE TABLE IF NOT EXISTS soap_limits (
    period ENUM('day', 'week', 'month', 'year') PRIMARY KEY COMMENT 'month is 30 days, year is 365',
    max_soaps INT UNSIGNED NOT NULL,
    set_by BIGINT UNSIGNED NULL,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

-- Notes Soapers and Staff leave on a user with .note, shown on .helpee and never to the helpee
CREATE TABLE IF NOT EXISTS user_notes (
    id INT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    user_id BIGINT UNSIGNED NOT NULL,
    author_id BIGINT UNSIGNED NOT NULL,
    note TEXT NOT NULL,
    created_at DATETIME NOT NULL,
    KEY idx_user (user_id)
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

-- Each bot writes its row every minute while it's connected to Discord. maid-cat alerts when soap-cat's goes stale
CREATE TABLE IF NOT EXISTS bot_heartbeats (
    bot VARCHAR(32) PRIMARY KEY,
    beat_at DATETIME NOT NULL COMMENT 'UTC',
    latency_ms INT UNSIGNED NULL COMMENT 'Discord gateway latency'
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

-- Serials Staff blocked with .restrictserial. A soap-queue request with one can't be started until it's lifted
CREATE TABLE IF NOT EXISTS serial_restrictions (
    id INT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    serial_base VARCHAR(16) NOT NULL COMMENT 'serial without the check digit, so the 8 and 9 digit forms match',
    serial VARCHAR(16) NOT NULL COMMENT 'as Staff typed it',
    moderator_id BIGINT UNSIGNED NULL,
    reason VARCHAR(512) NULL,
    created_at DATETIME NOT NULL,
    ended_at DATETIME NULL,
    ended_by BIGINT UNSIGNED NULL,
    KEY idx_serial (serial_base, ended_at)
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

-- Every time a restricted user was blocked from opening a SOAP or NNID channel, so a new account that turns up
-- right after can be flagged in soap-queue as a possible alt
CREATE TABLE IF NOT EXISTS blocked_attempts (
    id INT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    user_id BIGINT UNSIGNED NOT NULL,
    kind ENUM('SOAP', 'NNID') NOT NULL,
    attempted_at DATETIME NOT NULL COMMENT 'UTC',
    KEY idx_attempted (attempted_at)
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

-- Consoles seen in uploaded essential.exefs files, by a one-way hash of the console's OTP. The OTP is unique to
-- each console and never changes, even if its serial or secinfo does. The file itself is never kept here
CREATE TABLE IF NOT EXISTS console_sightings (
    fingerprint CHAR(64) NOT NULL COMMENT 'SHA-256 of the OTP, whose first 12 characters are shown as the console ID',
    user_id BIGINT UNSIGNED NOT NULL COMMENT 'the helpee who uploaded it',
    channel_id BIGINT UNSIGNED NOT NULL,
    serial_base VARCHAR(16) NOT NULL COMMENT 'serial in the secinfo of that upload, without the check digit',
    serial VARCHAR(16) NOT NULL,
    first_seen DATETIME NOT NULL COMMENT 'UTC',
    last_seen DATETIME NOT NULL COMMENT 'UTC',
    PRIMARY KEY (fingerprint, user_id, channel_id, serial_base),
    KEY idx_user (user_id),
    KEY idx_serial (serial_base)
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

-- Every error code a helpee reported through the help buttons, so Soapers can see which errors come up most
-- and developers can see which ones still need an entry in error_codes.json
CREATE TABLE IF NOT EXISTS error_reports (
    id INT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    code CHAR(8) NOT NULL COMMENT 'like 022-2511',
    known TINYINT(1) NOT NULL COMMENT 'whether Maidy had steps for it when it was reported',
    user_id BIGINT UNSIGNED NOT NULL,
    channel_id BIGINT UNSIGNED NULL,
    kind ENUM('SOAP', 'NNID') NULL COMMENT 'the kind of channel it was reported in',
    reported_at DATETIME NOT NULL COMMENT 'UTC',
    KEY idx_reported (reported_at),
    KEY idx_code (code)
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
;

-- Links in the support links channel, kept up to date by Maidy. Staff change them with .addlink and .removelink
CREATE TABLE IF NOT EXISTS support_links (
    id INT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    section VARCHAR(100) NOT NULL COMMENT 'the heading the link is shown under',
    label VARCHAR(100) NOT NULL,
    url VARCHAR(500) NOT NULL,
    added_by BIGINT UNSIGNED NULL COMMENT 'NULL for the links it started with',
    added_at DATETIME NOT NULL COMMENT 'UTC',
    UNIQUE KEY uniq_url (url)
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
;

-- SOAPs approved during 3DS eShop maintenance, sent to soap-cat once it's over
CREATE TABLE IF NOT EXISTS held_soaps (
    channel_id BIGINT UNSIGNED PRIMARY KEY,
    soaper_id BIGINT UNSIGNED NOT NULL COMMENT 'who approved it, or Maidy for auto-approve',
    held_at DATETIME NOT NULL COMMENT 'UTC'
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
