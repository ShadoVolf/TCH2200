-- Справочник ролей и таблица пользователей для авторизации TCH2200 Web / RoketBot.
-- Выполнять на той же MySQL-базе, что и данные ТЧХ2200 (по умолчанию `coordinator`).
-- Приложение может создать эти таблицы само (ensure_auth_tables); скрипт — для ручного
-- развёртывания и для добавления пользователей напрямую в SQL.

CREATE TABLE IF NOT EXISTS users_roles_id (
    id INT PRIMARY KEY,
    name VARCHAR(100) NOT NULL
) ENGINE=MyISAM DEFAULT CHARSET=utf8 COLLATE=utf8_general_ci;

CREATE TABLE IF NOT EXISTS users (
    ID INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    login VARCHAR(64) NOT NULL,
    password CHAR(64) NOT NULL DEFAULT '',   -- открытым текстом или hex MD5/SHA-1/SHA-256
    Role INT,                                -- id из users_roles_id
    Name VARCHAR(100),
    UNIQUE KEY uq_users_login (login)
) ENGINE=MyISAM DEFAULT CHARSET=utf8 COLLATE=utf8_general_ci;

INSERT IGNORE INTO users_roles_id (id, name) VALUES (1, 'Администратор');
INSERT IGNORE INTO users_roles_id (id, name) VALUES (2, 'Оператор ПСИ');

-- Пример: пользователь с паролем SHA-256 от строки 'password123'
-- (можно сгенерировать: python -c "import hashlib;print(hashlib.sha256(b'password123').hexdigest())")
-- INSERT INTO users (login, password, Role, Name)
-- VALUES ('ivanov', 'ef92b778bafe771e89245b89ecbc08a44a4e166c06659911881f383d4473e94f', 2, 'Иванов И.И.');
