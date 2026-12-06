-- ============================================================================
-- Flowboard Kanban — Database Schema
-- MariaDB 12.x  |  Target: database `kanban`
--
-- Auth flow (OTP registration):
--   1. user_registrations  → created when the user submits the sign-up form
--      (stored as PENDING + OTP; NOT in the users table yet — anti-DDoS/anti-spam)
--   2. The system emails an OTP code
--   3. Correct OTP → data moves to the `users` table, the registration row is marked verified
--   4. user_password_reset_requests → OTP for password reset (same flow)
--
-- Conventions:
--   - Passwords are NEVER stored in plaintext, only as a hash (bcrypt/argon2 in the app layer).
--   - `name` and `email` are UNIQUE — no two users can share them.
--   - `access_token` → login session; `api_key` → MCP authentication.
-- ============================================================================

CREATE DATABASE IF NOT EXISTS kanban
  CHARACTER SET utf8mb4
  COLLATE utf8mb4_unicode_ci;

USE kanban;

-- ============================================================================
-- 1) users — final accounts. A row is ONLY created after the OTP is verified.
-- ============================================================================
CREATE TABLE IF NOT EXISTS users (
  id                BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  name              VARCHAR(60)  NOT NULL,
  email             VARCHAR(255) NOT NULL,
  password_hash     VARCHAR(255) NOT NULL,                -- bcrypt/argon2 hash, not plaintext
  image             VARCHAR(512) NULL,                    -- URL/path avatar
  access_token      CHAR(64)     NULL,                    -- login token (session)
  access_token_expires_at TIMESTAMP NULL,
  api_key           CHAR(64)     NULL,                    -- for MCP authentication
  email_verified_at TIMESTAMP    NULL,
  last_login_at     TIMESTAMP    NULL,
  created_at        TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at        TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  UNIQUE KEY uq_users_name      (name),
  UNIQUE KEY uq_users_email     (email),
  UNIQUE KEY uq_users_api_key   (api_key),
  UNIQUE KEY uq_users_access_token (access_token),
  KEY idx_users_access_token_exp (access_token_expires_at)
) ENGINE=InnoDB;

-- ============================================================================
-- 2) user_registrations — pending signup. ANTI-DDoS: the user is not in `users`
--    until the correct OTP is entered. The app layer ignores expired rows.
-- ============================================================================
CREATE TABLE IF NOT EXISTS user_registrations (
  id                BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  name              VARCHAR(60)  NOT NULL,
  email             VARCHAR(255) NOT NULL,
  password_hash     VARCHAR(255) NOT NULL,                -- hash, plaintext is never stored
  image             VARCHAR(512) NULL,
  otp_code_hash     CHAR(64)     NOT NULL,                -- SHA-256 of the OTP (the OTP itself is not stored)
  otp_expires_at    TIMESTAMP    NOT NULL,
  otp_attempts      TINYINT UNSIGNED NOT NULL DEFAULT 0,  -- limits OTP brute force (max 5)
  is_verified       TINYINT(1)   NOT NULL DEFAULT 0,      -- 1 = correct OTP, data already moved to users
  ip_address        VARBINARY(16) NULL,                   -- IPv4/IPv6 (for anti-DDoS rate limiting)
  created_at        TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at        TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  UNIQUE KEY uq_registrations_email (email),              -- 1 pending signup per email
  KEY idx_registrations_otp_exp (otp_expires_at, is_verified)
) ENGINE=InnoDB;

-- ============================================================================
-- 3) user_password_reset_requests — OTP reset password
-- ============================================================================
CREATE TABLE IF NOT EXISTS user_password_reset_requests (
  id                BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  user_id           BIGINT UNSIGNED NULL,                 -- NULL if the email is unknown (do not reveal that)
  email             VARCHAR(255) NOT NULL,
  otp_code_hash     CHAR(64)     NOT NULL,
  otp_expires_at    TIMESTAMP    NOT NULL,
  otp_attempts      TINYINT UNSIGNED NOT NULL DEFAULT 0,
  is_used           TINYINT(1)   NOT NULL DEFAULT 0,      -- 1 = OTP already used
  ip_address        VARBINARY(16) NULL,
  created_at        TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at        TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  KEY idx_reset_user  (user_id),
  KEY idx_reset_email (email, is_used, otp_expires_at)
) ENGINE=InnoDB;

-- ============================================================================
-- 4) boards / columns / cards — core Kanban data, owned by a user
-- ============================================================================
CREATE TABLE IF NOT EXISTS boards (
  id          BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  user_id     BIGINT UNSIGNED NOT NULL,
  name        VARCHAR(120) NOT NULL,
  position    INT UNSIGNED NOT NULL DEFAULT 0,
  created_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  KEY idx_boards_user (user_id, position),
  CONSTRAINT fk_boards_user FOREIGN KEY (user_id)
    REFERENCES users(id) ON DELETE CASCADE
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS boards_columns (
  id          BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  board_id    BIGINT UNSIGNED NOT NULL,
  name        VARCHAR(120) NOT NULL,
  position    INT UNSIGNED NOT NULL DEFAULT 0,
  created_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  KEY idx_columns_board (board_id, position),
  CONSTRAINT fk_columns_board FOREIGN KEY (board_id)
    REFERENCES boards(id) ON DELETE CASCADE
) ENGINE=InnoDB;

CREATE TABLE IF NOT EXISTS cards (
  id          BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  column_id   BIGINT UNSIGNED NOT NULL,
  title       VARCHAR(255) NOT NULL,
  description TEXT NULL,
  position    INT UNSIGNED NOT NULL DEFAULT 0,
  created_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (id),
  KEY idx_cards_column (column_id, position),
  CONSTRAINT fk_cards_column FOREIGN KEY (column_id)
    REFERENCES boards_columns(id) ON DELETE CASCADE
) ENGINE=InnoDB;

-- ============================================================================
-- 5) Helper VIEW: pending registrations still valid (not expired and not verified)
-- ============================================================================
CREATE OR REPLACE VIEW v_pending_registrations AS
SELECT id, name, email, image, otp_expires_at, otp_attempts, created_at
FROM user_registrations
WHERE is_verified = 0
  AND otp_expires_at > CURRENT_TIMESTAMP;

-- ============================================================================
-- 6) Seed: first admin user.
--    Default password: "ocean" — CHANGE it after the first login.
--    The bcrypt hash below = bcrypt("ocean") cost 10.
-- ============================================================================
INSERT INTO users (name, email, password_hash, email_verified_at)
VALUES ('ocean', 'ocean@local', '$2b$10$CwTycUXWue0Thq9StjUM0uJ8DGw5nMhFv8gKmfyF9Jx0R6B8XHm2W', NOW())
ON DUPLICATE KEY UPDATE name = VALUES(name);
