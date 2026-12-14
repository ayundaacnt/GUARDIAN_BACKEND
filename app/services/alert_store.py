"""Firestore alert storage + lookup penerima push."""

import logging
from typing import Any, Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)


def alert_exists(dedup_key: str) -> bool:
    """True bila alert dengan dedup_key ini sudah tersimpan.

    Dipakai untuk melewati penjelasan Gemini pada pesan yang dikirim ulang
    (mis. NLS dinyalakan ulang). write_alert tetap jadi penjaga akhir kalau
    dua request identik masuk bersamaan.
    """
    from app.firebase_admin_client import get_firestore

    return get_firestore().collection("alerts").document(dedup_key).get().exists


def write_alert(dedup_key: str, data: Dict[str, Any]) -> bool:
    """Tulis dokumen alert ke Firestore dengan dedup_key sebagai ID dokumen.

    Returns:
        True  -> alert BARU dibuat (boleh kirim push).
        False -> alert duplikat (jangan kirim push lagi).
    """
    from app.firebase_admin_client import get_firestore

    db = get_firestore()
    doc_ref = db.collection("alerts").document(dedup_key)

    try:
        doc_ref.create(data)
        logger.info("Alert stored: dedup_key=%s", dedup_key)
        return True
    except Exception as exc:
        exc_name = type(exc).__name__
        if "Conflict" in exc_name or "AlreadyExists" in exc_name:
            logger.info("Duplicate alert ignored: dedup_key=%s", dedup_key)
            return False
        logger.exception("Failed to store alert: dedup_key=%s", dedup_key)
        raise


def update_alert_explanation(
    dedup_key: str,
    penjelasan: str,
    kata_kunci: list,
    sumber: str,
    explain_ms: float,
) -> None:
    """Timpa penjelasan/kata_kunci alert yang sudah tersimpan.

    Dipakai saat penjelasan selesai di background, setelah alert sempat
    ditulis & push dikirim dengan penjelasan kosong (lihat classify.py)
    supaya orang tua tidak menunggu Gemini untuk dapat alert.
    """
    from app.firebase_admin_client import get_firestore

    try:
        get_firestore().collection("alerts").document(dedup_key).update({
            "penjelasan": penjelasan,
            "kata_kunci": kata_kunci,
        })
        logger.info(
            "Alert explanation updated: dedup_key=%s sumber=%s explain_ms=%.0f",
            dedup_key, sumber, explain_ms,
        )
    except Exception:
        logger.exception(
            "Failed to update alert explanation: dedup_key=%s", dedup_key
        )


def next_alert_sequence_for_sender(uid_anak: str, pengirim: str) -> int:
    """Nomor urut alert bully ke-berapa dari pengirim ini ke anak ini.

    Dulu dihitung dengan query count() lalu +1 di caller, dalam dua langkah
    terpisah yang tidak atomik. Kalau beberapa pesan dari pengirim yang sama
    diklasifikasi hampir bersamaan (mis. WhatsApp mengirim beberapa pesan
    beruntun), dua request bisa membaca count yang sama sebelum salah satunya
    sempat menulis, menghasilkan nomor yang tidak berurutan (mis. 3 lalu 2).
    Counter per-pengirim di sini di-increment lewat transaksi Firestore
    supaya baca+tulis jadi satu operasi atomik.
    """
    from firebase_admin import firestore as fa_firestore

    from app.firebase_admin_client import get_firestore

    db = get_firestore()
    counter_ref = db.collection("alert_sender_counters").document(
        f"{uid_anak}__{pengirim}"
    )

    @fa_firestore.transactional
    def _increment(transaction: fa_firestore.Transaction) -> int:
        snap = counter_ref.get(transaction=transaction)
        current = snap.get("jumlah") if snap.exists else 0
        new_value = (current or 0) + 1
        transaction.set(counter_ref, {"jumlah": new_value}, merge=True)
        return new_value

    return _increment(db.transaction())


def parent_uids_for_child(child_uid: str) -> List[str]:
    """UID semua orang tua dengan pairing aktif ke anak ini (maks. 2)."""
    from app.firebase_admin_client import get_firestore

    db = get_firestore()
    uids: List[str] = []
    for snap in db.collection("pairings").where("uid_anak", "==", child_uid).stream():
        d = snap.to_dict() or {}
        parent_uid = d.get("uid_orangtua")
        if d.get("status", "active") == "active" and parent_uid:
            if parent_uid not in uids:
                uids.append(parent_uid)
    return uids


def threshold_for_level(level: Any, config) -> float:
    """Ambang probabilitas untuk satu tingkat pilihan orang tua.

    Nilai kosong / tidak dikenal jatuh ke tingkat default, supaya dokumen
    user lama (tanpa pilihan) dan data rusak tidak pernah membuat alert hilang
    atau server error.
    """
    levels = config.THRESHOLD_LEVELS
    if isinstance(level, str) and level in levels:
        return levels[level]
    return levels[config.DEFAULT_THRESHOLD_LEVEL]


def parent_thresholds_for_child(child_uid: str, config) -> Dict[str, float]:
    """Ambang tiap orang tua anak ini: ``{uid_orangtua: ambang}``.

    Dibaca dari ``users/{uid}.tingkat_ambang`` (diatur orang tua di app).
    Kosong bila anak tidak punya pairing aktif.
    """
    from app.firebase_admin_client import get_firestore

    db = get_firestore()
    result: Dict[str, float] = {}
    for parent_uid in parent_uids_for_child(child_uid):
        data = db.collection("users").document(parent_uid).get().to_dict() or {}
        result[parent_uid] = threshold_for_level(data.get("tingkat_ambang"), config)
    return result


def _tokens_of(db, uid: str) -> List[str]:
    snap = db.collection("users").document(uid).get()
    data = snap.to_dict() or {}
    return [t for t in data.get("fcm_tokens", []) if isinstance(t, str) and t]


def parent_tokens_for_child(child_uid: str) -> List[str]:
    """Token FCM semua orang tua anak, tanpa duplikat.

    Token yang juga tersimpan di dokumen anak sendiri dibuang: itu pasti
    token HP anak yang nyasar ke akun orang tua.
    """
    from app.firebase_admin_client import get_firestore

    db = get_firestore()
    child_tokens = set(_tokens_of(db, child_uid))

    parent_uids = parent_uids_for_child(child_uid)
    tokens: List[str] = []
    for parent_uid in parent_uids:
        for t in _tokens_of(db, parent_uid):
            if t not in child_tokens and t not in tokens:
                tokens.append(t)

    logger.info(
        "Push recipients: child=%s parents=%d tokens=%d",
        child_uid, len(parent_uids), len(tokens),
    )
    return tokens


def remove_tokens_everywhere(
    tokens: Iterable[str], except_uid: Optional[str] = None
) -> None:
    """Hapus token dari semua dokumen user yang menyimpannya.

    ``except_uid`` dilewati (pemilik token yang sah, mis. saat klaim token).
    """
    from firebase_admin import firestore as fa_firestore

    from app.firebase_admin_client import get_firestore

    db = get_firestore()
    for token in tokens:
        try:
            for snap in (
                db.collection("users")
                .where("fcm_tokens", "array_contains", token)
                .stream()
            ):
                if snap.id == except_uid:
                    continue
                snap.reference.update(
                    {"fcm_tokens": fa_firestore.ArrayRemove([token])}
                )
                logger.info("Removed stale token from users/%s", snap.id)
        except Exception:
            logger.exception("Failed to remove stale token")