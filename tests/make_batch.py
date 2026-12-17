"""Генератор тестовых SQLite-файлов ТЧХ2200 (как пишет программа установки)."""
from __future__ import annotations

import sqlite3
from pathlib import Path

BATCH_SCHEMA = """
CREATE TABLE Batch (
    Uid TEXT, FileName TEXT, ReferenceFrequency REAL, Power REAL,
    ReferenceCL REAL, Resistance REAL
)
"""

ITEM_SCHEMA = """
CREATE TABLE Item (Serial TEXT);
CREATE TABLE ItemRun (
    Id INTEGER PRIMARY KEY, BatchUid TEXT, StartDate TEXT, StopDate TEXT,
    Duration INTEGER, State TEXT, ToleranceId INTEGER, Tolerance REAL,
    FileName TEXT, ReferenceFrequency REAL, Mode TEXT, ReferenceCL REAL,
    Power REAL, Resistance REAL, ActiveNetwork TEXT, PL TEXT,
    Position INTEGER, ThermalProfileId TEXT, ThermalProfileName TEXT,
    PalletName TEXT
);
CREATE TABLE Measurement (
    Id INTEGER PRIMARY KEY, RunId INTEGER, TimeStamp TEXT,
    Temperature REAL, TemperatureSetPoint REAL, SoakTime REAL,
    Status TEXT, Tolerance REAL, ActualFR REAL, ActualFL REAL,
    FR REAL, FR_STATUS TEXT, FL REAL, FL_STATUS TEXT,
    RR REAL, RR_STATUS TEXT, RL REAL, RL_STATUS TEXT,
    C0 REAL, C0_STATUS TEXT, C1 REAL, C1_STATUS TEXT,
    Q REAL, Q_STATUS TEXT, L REAL, L_STATUS TEXT,
    Mode TEXT, PL TEXT,
    "C0-0" REAL, "C0-0_UNIT" TEXT, "C0-0_STATUS" TEXT,
    "C0-1" REAL, "C0-1_UNIT" TEXT, "C0-1_STATUS" TEXT,
    "C0C1" REAL, "C0C1_UNIT" TEXT, "C0C1_STATUS" TEXT
)
"""


def make_batch_dir(root: Path, number: int = 1, date: str = "2026_01_05",
                   msk_name: str = "MSK-001", batch_uid: str = "uid-123",
                   serial: str = "SN-0001") -> Path:
    """Каталог батча: batch.N.config.db + item.1.db с 1 запуском и 3 измерениями."""
    d = root / f"{number} {date} {msk_name}"
    d.mkdir(parents=True, exist_ok=True)

    batch_file = d / f"batch.{number}.config.db"
    conn = sqlite3.connect(batch_file)
    conn.execute(BATCH_SCHEMA)
    conn.execute(
        "INSERT INTO Batch VALUES (?, ?, ?, ?, ?, ?)",
        (batch_uid, "SPC-TEST.spc", 5e6, 10.0, 12.0, 50.0))
    conn.commit()
    conn.close()

    item_file = d / "item.1.db"
    conn = sqlite3.connect(item_file)
    conn.executescript(ITEM_SCHEMA)
    conn.execute("INSERT INTO Item VALUES (?)", (serial,))
    conn.execute(
        "INSERT INTO ItemRun (Id, BatchUid, StartDate, StopDate, Duration, State, "
        "ToleranceId, Tolerance, FileName, ReferenceFrequency, Mode, ReferenceCL, "
        "Power, Resistance, ActiveNetwork, PL, Position, ThermalProfileId, "
        "ThermalProfileName, PalletName) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (1, batch_uid, "2026-01-05 10:00:00", "2026-01-05 10:05:00", 300,
         "OK", 1, 5.0, "spc.spc", 5e6, "CL", 12.0, 10.0, 50.0, "A", "PL1",
         3, "tp-1", "Профиль 1", "Pallet-01"))
    for i in range(3):
        conn.execute(
            'INSERT INTO Measurement (RunId, TimeStamp, Temperature, FR, FR_STATUS, '
            'FL, FL_STATUS, RR, RL, C0, C1, Q, L, "C0-0", "C0-0_UNIT", '
            '"C0-0_STATUS", "C0-1", "C0-1_UNIT", "C0-1_STATUS", "C0C1", '
            '"C0C1_UNIT", "C0C1_STATUS") '
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (1, f"2026-01-05 10:0{i}:00", 25.0 + i, 4_999_900 + i, "OK",
             4_999_800 + i, "OK", 100.0, 90.0, 1.5e-12, 2.0e-12, 50000, 0.01,
             1.0e-12 + i, "pF", "OK", 1.1e-12 + i, "pF", "OK",
             2.2e-12 + i, "pF", "OK"))
    conn.commit()
    conn.close()
    return d


def append_measurements(item_file: Path, timestamps: list[str]) -> None:
    """Дописывает измерения в существующий item-файл (имитация источника)."""
    conn = sqlite3.connect(item_file)
    for ts in timestamps:
        conn.execute(
            "INSERT INTO Measurement (RunId, TimeStamp, Temperature, FR) "
            "VALUES (1, ?, 30.0, 5000000)", (ts,))
    conn.commit()
    conn.close()
    # гарантированно меняем mtime (разрешение времени на некоторых ФС ~1 с)
    import os
    st = os.stat(item_file)
    os.utime(item_file, (st.st_atime + 2, st.st_mtime + 2))


def corrupt_file(path: Path) -> None:
    path.write_bytes(b"NOT A SQLITE DATABASE" * 10)
