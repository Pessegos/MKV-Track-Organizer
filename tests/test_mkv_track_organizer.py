import argparse
import sys
from pathlib import Path

import pytest

import mkv_track_organizer as m


def subtitle_track(track_id: int, language: str = "eng", size_class: str = "large") -> m.TrackInfo:
    track = m.TrackInfo(
        id=track_id,
        type="subtitles",
        codec="SubRip/SRT",
        codec_id="S_TEXT/UTF8",
        language=language,
        output_language=language,
        language_name=m.language_display_name(language),
        original_name="",
        order=track_id,
        properties={},
    )
    track.analysis = m.SubtitleAnalysis(size_bytes=0, size_class=size_class)
    return track


def pgs_subtitle_track(
    track_id: int,
    language: str = "por",
    size_bytes: int = 4_000_000,
    size_class: str = "large",
    display_events: int = 900,
) -> m.TrackInfo:
    track = m.TrackInfo(
        id=track_id,
        type="subtitles",
        codec="HDMV PGS",
        codec_id="S_HDMV/PGS",
        language=language,
        output_language=language,
        language_name=m.language_display_name(language),
        original_name="",
        order=track_id,
        properties={},
    )
    track.analysis = m.SubtitleAnalysis(
        size_bytes=size_bytes,
        size_class=size_class,
        pgs=m.PgsStats(display_events=display_events),
    )
    return track


def audio_track(
    track_id: int,
    language: str = "eng",
    codec: str = "DTS-HD Master Audio",
    codec_id: str = "A_DTS",
    channels: int | None = 6,
    original_name: str = "",
) -> m.TrackInfo:
    return m.TrackInfo(
        id=track_id,
        type="audio",
        codec=codec,
        codec_id=codec_id,
        language=language,
        output_language=language,
        language_name=m.language_display_name(language),
        original_name=original_name,
        order=track_id,
        properties={},
        channels=channels,
    )


def video_track(track_id: int = 0) -> m.TrackInfo:
    return m.TrackInfo(
        id=track_id,
        type="video",
        codec="HEVC",
        codec_id="V_MPEGH/ISO/HEVC",
        language="und",
        output_language="und",
        language_name=m.language_display_name("und"),
        original_name="",
        order=track_id,
        properties={},
    )


def test_subtitle_analysis_uses_outputs_recovered_by_mkvextract(tmp_path: Path, monkeypatch, capsys) -> None:
    input_path = tmp_path / "damaged-source.mkv"
    input_path.write_bytes(b"")
    subtitle = subtitle_track(3)

    def fake_run(command, **_kwargs):
        output_path = Path(command[-1].split(":", 1)[1])
        output_path.write_text("1\n00:00:01,000 --> 00:00:02,000\nRecovered subtitle\n", encoding="utf-8")
        return m.subprocess.CompletedProcess(
            command,
            1,
            stdout="Warning: Matroska structure error; resyncing successful.\n",
            stderr="",
        )

    monkeypatch.setattr(m.subprocess, "run", fake_run)

    m.analyze_subtitle_sizes(input_path, [subtitle], Path("mkvextract"))

    assert subtitle.analysis is not None
    assert subtitle.analysis.size_bytes > 0
    assert "recovered usable output" in capsys.readouterr().out


def test_subtitle_analysis_is_reused_for_an_unchanged_file(tmp_path: Path, monkeypatch) -> None:
    input_path = tmp_path / "source.mkv"
    input_path.write_bytes(b"x")
    calls: list[list[str]] = []

    def fake_run(command, **_kwargs):
        calls.append(command)
        for spec in command[command.index(str(input_path)) + 1 :]:
            Path(spec.split(":", 1)[1]).write_text("1\n00:00:01,000 --> 00:00:02,000\nHello\n", encoding="utf-8")
        return m.subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(m.subprocess, "run", fake_run)

    first = subtitle_track(3)
    m.analyze_subtitle_sizes(input_path, [first], Path("mkvextract"))
    first.analysis.text_sample = "changed later by OCR"
    second = subtitle_track(3)
    m.analyze_subtitle_sizes(input_path, [second], Path("mkvextract"))

    assert len(calls) == 1
    assert second.analysis is not first.analysis
    assert second.analysis.size_bytes == first.analysis.size_bytes
    assert "Hello" in second.analysis.text_sample

    input_path.write_bytes(b"changed file")
    m.analyze_subtitle_sizes(input_path, [subtitle_track(3)], Path("mkvextract"))
    assert len(calls) == 2


def test_subtitle_analysis_rejects_mkvextract_warning_without_outputs(
    tmp_path: Path,
    monkeypatch,
) -> None:
    input_path = tmp_path / "failed-source.mkv"
    input_path.write_bytes(b"")
    subtitle = subtitle_track(3)
    monkeypatch.setattr(
        m.subprocess,
        "run",
        lambda command, **_kwargs: m.subprocess.CompletedProcess(
            command,
            1,
            stdout="Warning: output could not be recovered.\n",
            stderr="",
        ),
    )

    with pytest.raises(m.OrganizerError, match="Failed to extract subtitles"):
        m.analyze_subtitle_sizes(input_path, [subtitle], Path("mkvextract"))


def test_language_names_and_aliases() -> None:
    assert m.normalize_language_code("pt-PT") == "pt-PT"
    assert m.language_display_name("pt-PT") == "Portuguese (Iberian)"
    assert m.language_display_name("es-ES") == "Spanish (Castilian)"
    assert m.normalize_language_code("zh-HK") == "zh-HK"
    assert m.language_display_name("zh-HK") == "Chinese (Hong Kong)"
    assert m.normalize_language_code("zh-TW") == "zh-TW"
    assert m.language_display_name("zh-TW") == "Chinese (Taiwan)"
    assert m.language_display_name("cmn") == "Mandarin Chinese"
    assert m.language_display_name("yue") == "Cantonese"
    assert m.normalize_language_code("or") == "ori"
    assert m.language_display_name("ori") == "Odia"
    assert m.normalize_language_code("is") == "ice"
    assert m.language_display_name("ice") == "Icelandic"
    assert m.normalize_language_code("mk") == "mk"
    assert m.language_display_name("mk") == "Macedonian"
    assert m.normalize_language_code("sk") == "sk"
    assert m.language_display_name("sk") == "Slovak"
    assert m.normalize_language_code("nb") == "nob"
    assert m.normalize_language_code("nob") == "nob"
    assert m.language_display_name("nb") == "Norwegian Bokmål"
    assert m.language_display_name("nob") == "Norwegian Bokmål"
    assert m.normalize_language_code("nn") == "nno"
    assert m.language_display_name("nno") == "Norwegian Nynorsk"
    assert m.language_for_mkvmerge("nob") == "nb"
    assert m.legacy_language_for_mkvpropedit("nob") == "nob"
    assert m.ietf_language_for_mkvpropedit("nob") == "nb"
    assert m.normalize_language_code("msa") == "may"
    assert m.normalize_language_code("ms") == "may"
    assert m.language_display_name("msa") == "Malay"
    assert m.normalize_language_from_properties("und", "Malay") == "may"
    assert m.ietf_language_for_mkvpropedit("may") == "ms"
    assert m.normalize_language_code("nl-BE") == "nl-BE"
    assert m.normalize_language_code("vls") == "nl-BE"
    assert m.language_display_name("nl-BE") == "Dutch (Flemish)"
    assert m.legacy_language_for_mkvpropedit("nl-BE") == "dut"
    assert m.ietf_language_for_mkvpropedit("nl-BE") == "nl-BE"


def test_undetermined_language_uses_generic_mkvtoolnix_name_catalog() -> None:
    catalog = """English language name | ISO 639-3 code | ISO 639-2 code | ISO 639-1 code
----------------------+----------------+----------------+---------------
Maori                 | mao            | mao            | mi
Welsh                 | cym            | wel            | cy
Zulu                  | zul            | zul            | zu
"""
    assert m.register_mkvtoolnix_language_catalog(catalog) == 3

    assert m.normalize_language_code("mi") == "mao"
    assert m.normalize_language_code("cym") == "wel"
    assert m.normalize_language_from_properties("und", "Maori") == "mao"
    assert m.normalize_language_from_properties("und", "Welsh - E-AC-3 5.1") == "wel"
    assert m.normalize_language_from_properties("und", "Audio Zulu Commentary") == "zul"
    assert m.normalize_language_from_properties("fre", "Maori") == "fre"
    assert m.language_display_name("mao") == "Maori"
    assert m.ietf_language_for_mkvpropedit("mao") == "mi"


def test_build_tracks_recovers_maori_audio_from_undetermined_tag() -> None:
    metadata = {
        "tracks": [
            {
                "id": 14,
                "type": "audio",
                "codec": "E-AC-3",
                "properties": {
                    "audio_channels": 6,
                    "codec_id": "A_EAC3",
                    "language": "und",
                    "track_name": "Maori",
                },
            }
        ]
    }

    track = m.build_tracks(metadata)[0]
    m.apply_audio_names([track], "language-format")

    assert track.language == "mao"
    assert track.output_language == "mao"
    assert track.language_name == "Maori"
    assert track.suggested_name == "Maori - E-AC-3 5.1"


def test_language_hints_fix_wrong_metadata_language() -> None:
    assert m.normalize_language_from_properties("or", "Français (Canadien)") == "fr-CA"
    assert m.normalize_language_from_properties("und", "Taiwan") == "zh-TW"
    assert m.normalize_language_from_properties("zh", "Chinese (Hong Kong)") == "zh-HK"
    assert m.normalize_language_from_properties("zh", "Chinese (Simplified)") == "zh-Hans"
    assert m.normalize_language_from_properties("zh", "Mandarin") == "cmn"
    assert m.normalize_language_from_properties("zh", "Taiwanese Mandarin") == "zh-TW"
    assert m.normalize_language_from_properties("yue", "Cantonese") == "yue"
    assert m.normalize_language_from_properties("por", "European (Forced)") == "pt-PT"
    assert m.normalize_language_from_properties("spa", "European") == "es-ES"
    assert m.normalize_language_from_properties("fre", "European") == "fr-FR"
    assert m.normalize_language_from_properties("dut", "Flemish") == "nl-BE"


def test_language_variant_region_hints_are_generic() -> None:
    assert m.normalize_language_from_properties("fr", "French (Canada)") == "fr-CA"
    assert m.normalize_language_from_properties("es", "Spanish (Latin America)") == "es-419"
    assert m.normalize_language_from_properties("pt", "Portuguese (Brazil)") == "pt-BR"
    assert m.normalize_language_from_properties("pt", "Portuguese (Portugal)") == "pt-PT"
    assert m.normalize_language_from_properties("nl", "Dutch (Belgium)") == "nl-BE"
    assert m.normalize_language_from_properties("en", "English (Australia)") == "en-AU"
    assert m.normalize_language_from_properties("de", "German (Austria)") == "de-AT"
    assert m.normalize_language_from_properties("zh", "Chinese (Taiwan)") == "zh-TW"
    assert m.normalize_language_from_properties("zh", "cmn-TW--forced--") == "zh-TW"


def test_duplicate_detection_respects_language_variants_from_track_names() -> None:
    french = audio_track(8, "fr", codec="E-AC-3", codec_id="A_EAC3", channels=6, original_name="French")
    canadian = audio_track(9, "fr", codec="E-AC-3", codec_id="A_EAC3", channels=6, original_name="French (Canada)")
    for track in [french, canadian]:
        language = m.normalize_language_from_properties(track.language, track.original_name)
        track.language = language
        track.output_language = language
        track.language_name = m.language_display_name(language)

    m.detect_duplicate_tracks(Path("mulanv2-tagless.mka"), [french, canadian], [])

    assert french.output_language == "fre"
    assert canadian.output_language == "fr-CA"
    assert not french.duplicate_group
    assert not canadian.duplicate_group


def test_duplicate_detection_keeps_taiwanese_mandarin_separate() -> None:
    mandarin = audio_track(17, "zh", codec="E-AC-3", codec_id="A_EAC3", channels=6, original_name="Mandarin")
    taiwanese = audio_track(
        27,
        "zh",
        codec="E-AC-3",
        codec_id="A_EAC3",
        channels=6,
        original_name="Taiwanese Mandarin",
    )
    for track in [mandarin, taiwanese]:
        language = m.normalize_language_from_properties(track.language, track.original_name)
        track.language = language
        track.output_language = language
        track.language_name = m.language_display_name(language)

    m.detect_duplicate_tracks(Path("mulanv2-tagless.mka"), [mandarin, taiwanese], [])

    assert mandarin.output_language == "cmn"
    assert taiwanese.output_language == "zh-TW"
    assert not mandarin.duplicate_group
    assert not taiwanese.duplicate_group


def test_audio_name_auto_keeps_format_only_for_single_language() -> None:
    english_main = audio_track(1, "eng", channels=6)
    english_commentary = audio_track(2, "eng", codec="AC-3", codec_id="A_AC3", channels=2)
    english_commentary.role = "commentary"

    m.apply_audio_names([english_main, english_commentary], "auto")

    assert english_main.suggested_name == "DTS-HD MA 5.1"
    assert english_commentary.suggested_name == "AC-3 2.0 Commentary"


def test_audio_name_auto_adds_language_for_multiple_languages() -> None:
    english = audio_track(1, "eng", channels=6)
    japanese = audio_track(2, "jpn", codec="FLAC", codec_id="A_FLAC", channels=2)

    m.apply_audio_names([english, japanese], "auto")

    assert english.suggested_name == "English - DTS-HD MA 5.1"
    assert japanese.suggested_name == "Japanese - FLAC 2.0"


def test_audio_name_style_keep_preserves_original_name() -> None:
    track = audio_track(1, "fre", original_name="VFQ 5.1")

    m.apply_audio_names([track], "keep")

    assert track.suggested_name == "VFQ 5.1"


def test_preserve_commentary_names_keeps_existing_audio_commentary_name() -> None:
    track = audio_track(1, "eng", codec="AC-3", codec_id="A_AC3", channels=2, original_name="Commentary by Producer X")

    m.apply_audio_names([track], "auto")
    assert track.suggested_name == "AC-3 2.0 Commentary"

    m.apply_preserved_commentary_names([track])

    assert track.suggested_name == "Commentary by Producer X"


def test_preserve_commentary_names_keeps_existing_subtitle_commentary_name() -> None:
    track = subtitle_track(2, "eng")
    track.original_name = "Commentary by Producer X"
    track.role = "commentary"
    track.suggested_name = m.subtitle_track_name(track)

    m.apply_preserved_commentary_names([track])

    assert track.suggested_name == "Commentary by Producer X"


def test_variant_classifiers() -> None:
    assert m.classify_portuguese_variant("Onde está o telemóvel? Despacha-te.")["code"] == "pt-PT"
    assert m.classify_portuguese_variant("Cadê meu celular? Estou falando com você.")["code"] == "pt-BR"
    assert m.classify_spanish_variant("Vale, vosotros podéis coger el coche.")["code"] == "es-ES"
    assert m.classify_spanish_variant("Ustedes pueden manejar el carro hasta el departamento.")["code"] == "es-419"
    assert m.classify_french_variant("Mon char est au stationnement près du dépanneur.")["code"] == "fr-CA"
    assert m.classify_dutch_variant("Amai, dat is plezant. Ik heb goesting in frieten.")["code"] == "nl-BE"
    assert m.classify_chinese_variant("我們這個電話聲音還在門後。")["code"] == "zh-Hant"


def test_chinese_hong_kong_metadata_survives_traditional_ocr(tmp_path: Path) -> None:
    hong_kong = subtitle_track(21, "zh-HK")
    hong_kong.analysis.text_sample = "我們這個電話聲音還在門後。"

    m.detect_language_variants(tmp_path / "movie.mkv", [hong_kong], tmp_path / "cache")

    assert hong_kong.output_language == "zh-HK"
    assert hong_kong.language_name == "Chinese (Hong Kong)"


def test_chinese_taiwan_metadata_survives_traditional_ocr(tmp_path: Path) -> None:
    taiwan = subtitle_track(21, "zh-TW")
    taiwan.analysis.text_sample = "我們這個電話聲音還在門後。"

    m.detect_language_variants(tmp_path / "movie.mkv", [taiwan], tmp_path / "cache")

    assert taiwan.output_language == "zh-TW"
    assert taiwan.language_name == "Chinese (Taiwan)"


def test_mandarin_subtitle_can_be_classified_by_chinese_script(tmp_path: Path) -> None:
    mandarin = subtitle_track(21, "cmn")
    mandarin.analysis.text_sample = "我们这个电话声音还在门后。"

    m.detect_language_variants(tmp_path / "movie.mkv", [mandarin], tmp_path / "cache")

    assert mandarin.output_language == "zh-Hans"
    assert mandarin.language_name == "Chinese (Simplified)"


def test_mandarin_subtitle_without_text_stays_mandarin(tmp_path: Path) -> None:
    mandarin = subtitle_track(21, "cmn")

    m.detect_language_variants(tmp_path / "movie.mkv", [mandarin], tmp_path / "cache")

    assert mandarin.output_language == "cmn"
    assert mandarin.language_name == "Mandarin Chinese"


def test_mandarin_pgs_ocr_tries_both_chinese_script_models() -> None:
    mandarin = pgs_subtitle_track(21, "cmn")

    assert m.ocr_language_candidates_for_track(mandarin, "auto") == ["chi_sim", "chi_tra"]


def test_mandarin_pgs_ocr_uses_name_hint_only_for_engine_order() -> None:
    simplified = pgs_subtitle_track(21, "cmn")
    simplified.original_name = "Chinese (Mandarin Simplified)"
    traditional = pgs_subtitle_track(22, "cmn")
    traditional.original_name = "Chinese (Mandarin Traditional)"

    assert m.ocr_language_candidates_for_track(simplified, "auto") == ["chi_sim", "chi_tra"]
    assert m.ocr_language_candidates_for_track(traditional, "auto") == ["chi_tra", "chi_sim"]


def test_explicit_chinese_variant_pgs_still_triggers_validation_ocr() -> None:
    simplified = pgs_subtitle_track(21, "zh-Hans")

    assert m.should_ocr_for_language_variant_detection(simplified, {"chi": 1})
    assert m.ocr_language_candidates_for_track(simplified, "auto") == ["chi_sim", "chi_tra"]


def test_chinese_ocr_selection_prefers_script_evidence(tmp_path: Path) -> None:
    simplified = tmp_path / "simplified.srt"
    traditional = tmp_path / "traditional.srt"
    simplified.write_text("我们这个电话声音还在门后。", encoding="utf-8")
    traditional.write_text("hello", encoding="utf-8")

    selected = m.select_chinese_ocr_output([("chi_sim", simplified), ("chi_tra", traditional)])

    assert selected is not None
    assert selected[0] == "chi_sim"
    assert selected[1] == simplified


def test_pgs_display_set_sample_keeps_complete_events(tmp_path: Path) -> None:
    def segment(segment_type: int, payload: bytes = b"") -> bytes:
        return (
            b"PG"
            + (0).to_bytes(4, "big")
            + (0).to_bytes(4, "big")
            + bytes([segment_type])
            + len(payload).to_bytes(2, "big")
            + payload
        )

    sup_path = tmp_path / "input.sup"
    sample_path = tmp_path / "sample.sup"
    first_event = segment(0x16, b"first") + segment(0x80)
    second_event = segment(0x16, b"second") + segment(0x80)
    third_event = segment(0x16, b"third") + segment(0x80)
    sup_path.write_bytes(first_event + second_event + third_event)

    sampled = m.write_pgs_display_set_sample(sup_path, sample_path, max_display_sets=2)

    assert sampled == 2
    assert sample_path.read_bytes() == first_event + second_event


def test_run_process_with_timeout_emits_heartbeat() -> None:
    heartbeats: list[float] = []

    result = m.run_process_with_timeout(
        [sys.executable, "-c", "import time; time.sleep(0.25); print('ok')"],
        timeout_seconds=2,
        heartbeat_callback=heartbeats.append,
        heartbeat_interval_seconds=0.05,
    )

    assert result.returncode == 0
    assert "ok" in result.stdout
    assert heartbeats


def test_portuguese_variant_uses_known_iberian_vocabulary() -> None:
    result = m.classify_portuguese_variant(
        "Liga para o telemóvel. "
        "Vai de autocarro até à estação do comboio. "
        "Deixei o bilhete de identidade na casa de banho."
    )

    assert result["code"] == "pt-PT"
    assert result["pt_pt_score"] >= m.VARIANT_METADATA_OVERRIDE_MIN_SCORE


def test_portuguese_variant_uses_known_brazilian_vocabulary() -> None:
    result = m.classify_portuguese_variant(
        "Liga no celular. "
        "Pegue o ônibus até a delegacia. "
        "Deixei a carteira de identidade na geladeira."
    )

    assert result["code"] == "pt-BR"
    assert result["pt_br_score"] >= m.VARIANT_METADATA_OVERRIDE_MIN_SCORE


def test_spanish_variant_ignores_common_false_friends() -> None:
    result = m.classify_spanish_variant(
        "Segundo piso. Vale la pena mirarlo. "
        "Que sabe lo que vale una pierna."
    )

    assert result["code"] == "spa"


def test_spanish_variant_uses_repeated_ustedes_for_generic_latin_american() -> None:
    result = m.classify_spanish_variant(
        "Pero ustedes no la habrían visto. "
        "Estamos bien, ¿cómo están ustedes?"
    )

    assert result["code"] == "es-419"


def test_spanish_variant_uses_latam_floor_and_enojar_markers() -> None:
    result = m.classify_spanish_variant(
        "Enojaremos a los estadounidenses. "
        "¡Al piso! "
        "Te enojaste porque no lo dije la última vez."
    )

    assert result["code"] == "es-419"
    assert result["es_419_score"] >= m.VARIANT_METADATA_OVERRIDE_MIN_SCORE


def test_spanish_variant_treats_computadora_as_strong_latam_anchor() -> None:
    result = m.classify_spanish_variant("Se llama computadora.")

    assert result["code"] == "es-419"
    assert result["es_419_score"] >= m.VARIANT_METADATA_OVERRIDE_MIN_SCORE


def test_spanish_variant_uses_broader_latin_american_terms() -> None:
    result = m.classify_spanish_variant(
        "Estoy enojado. "
        "Maneja hasta el estacionamiento y toma el elevador. "
        "Necesito mis lentes."
    )

    assert result["code"] == "es-419"


def test_spanish_variant_uses_known_latin_american_vocabulary() -> None:
    result = m.classify_spanish_variant(
        "Deja el celular junto a la computadora. "
        "Compra jugo, frijoles y boletos. "
        "Estaciona el carro frente al departamento."
    )

    assert result["code"] == "es-419"
    assert result["es_419_score"] >= m.VARIANT_METADATA_OVERRIDE_MIN_SCORE


def test_spanish_variant_uses_broader_castilian_terms() -> None:
    result = m.classify_spanish_variant(
        "Estoy enfadado. "
        "Conduce el coche hasta el aparcamiento y sube por el ascensor. "
        "He perdido las gafas."
    )

    assert result["code"] == "es-ES"


def test_spanish_variant_uses_known_castilian_vocabulary() -> None:
    result = m.classify_spanish_variant(
        "Coge el móvil y apaga el ordenador. "
        "Compra zumo y patatas fritas. "
        "Deja el coche en el aparcamiento."
    )

    assert result["code"] == "es-ES"
    assert result["es_es_score"] >= m.VARIANT_METADATA_OVERRIDE_MIN_SCORE


def test_spanish_variant_ignores_mojibake_os_false_castilian_marker() -> None:
    result = m.classify_spanish_variant(
        "de secuencias de sue├▒os, "
        "que nunca he hecho en todos estos a├▒os. "
        "y creamos algunos dise├▒os."
    )

    assert result["code"] == "spa"
    assert result["es_es_score"] == 0


def test_spanish_variant_uses_enojar_and_ustedes_as_strong_latam_pair() -> None:
    result = m.classify_spanish_variant(
        "Estamos bien, ¿cómo están ustedes? "
        "Te enojaste porque no lo dije la última vez."
    )

    assert result["code"] == "es-419"
    assert result["es_419_score"] >= m.VARIANT_METADATA_OVERRIDE_MIN_SCORE


def test_spanish_variant_prefers_latam_despite_mojibake_years_noise() -> None:
    result = m.classify_spanish_variant(
        "Durante los ├║ltimos ocho a├▒os, "
        "manejas un auto de hace 10 a├▒os. "
        "trabajaban ustedes juntos. "
        "creadas enteramente por computadora."
    )

    assert result["code"] == "es-419"


def test_weak_spanish_ocr_does_not_override_explicit_variant(tmp_path: Path) -> None:
    spanish = subtitle_track(1, "es-ES", "large")
    spanish.analysis = m.SubtitleAnalysis(
        size_bytes=60_000,
        size_class="large",
        text_sample="Donde ustedes no han mirado. Vale la pena averiguarlo.",
    )

    m.detect_language_variants(tmp_path / "movie.mkv", [spanish], tmp_path / "cache")

    assert spanish.output_language == "es-ES"


def test_spanish_ocr_with_no_variant_markers_downgrades_explicit_variant() -> None:
    spanish = subtitle_track(1, "es-ES", "large")
    result = m.classify_spanish_variant(
        "de secuencias de sue├▒os, "
        "que nunca he hecho en todos estos a├▒os."
    )

    m.apply_language_variant_result(spanish, result)

    assert spanish.output_language == "spa"


def test_forced_spanish_name_variant_survives_no_marker_text() -> None:
    spanish = subtitle_track(1, "es-419", "small")
    spanish.original_name = "es-419--forced--"
    result = m.classify_spanish_variant("Atlantis.")

    m.apply_language_variant_result(spanish, result)

    assert spanish.output_language == "es-419"


def test_strong_spanish_ocr_overrides_explicit_variant(tmp_path: Path) -> None:
    spanish = subtitle_track(1, "es-ES", "large")
    spanish.analysis = m.SubtitleAnalysis(
        size_bytes=60_000,
        size_class="large",
        text_sample="Ustedes pueden manejar el carro. Dejé que se suba a mi auto.",
    )

    m.detect_language_variants(tmp_path / "movie.mkv", [spanish], tmp_path / "cache")

    assert spanish.output_language == "es-419"


def test_batch_variant_consensus_uses_clear_majority() -> None:
    votes = {"spa": ["es-419", "es-ES", "es-419"]}

    assert m.batch_language_variant_consensus_from_votes(votes) == {"spa": "es-419"}


def test_batch_variant_consensus_overrides_weak_track_metadata() -> None:
    spanish = subtitle_track(1, "es-ES", "large")
    spanish.analysis = m.SubtitleAnalysis(
        size_bytes=60_000,
        size_class="large",
        text_sample="Donde ustedes no han mirado. Vale la pena averiguarlo.",
    )
    result = m.classify_spanish_variant(spanish.analysis.text_sample)

    m.apply_language_variant_result(spanish, result)
    changes = m.apply_batch_language_variant_consensus(
        [spanish],
        {spanish.id: result},
        {"spa": "es-419"},
    )

    assert spanish.output_language == "es-419"
    assert changes


def test_batch_variant_consensus_does_not_override_strong_track_evidence() -> None:
    spanish = subtitle_track(1, "es-ES", "large")
    spanish.analysis = m.SubtitleAnalysis(
        size_bytes=60_000,
        size_class="large",
        text_sample="Vosotros podéis coger el coche. Vale, os veo luego.",
    )
    result = m.classify_spanish_variant(spanish.analysis.text_sample)

    changes = m.apply_batch_language_variant_consensus(
        [spanish],
        {spanish.id: result},
        {"spa": "es-419"},
    )

    assert spanish.output_language == "es-ES"
    assert changes == []


def test_batch_variant_consensus_does_not_override_strong_latin_american_track_evidence() -> None:
    spanish = subtitle_track(1, "es-419", "large")
    spanish.analysis = m.SubtitleAnalysis(
        size_bytes=60_000,
        size_class="large",
        text_sample=(
            "Estamos bien, ¿cómo están ustedes? "
            "Te enojaste porque no lo dije la última vez."
        ),
    )
    result = m.classify_spanish_variant(spanish.analysis.text_sample)

    changes = m.apply_batch_language_variant_consensus(
        [spanish],
        {spanish.id: result},
        {"spa": "es-ES"},
    )

    assert spanish.output_language == "es-419"
    assert changes == []


def test_batch_variant_consensus_does_not_override_explicit_name_variant() -> None:
    forced = subtitle_track(1, "pt-PT", "small")
    forced.original_name = "European (Forced)"
    forced.analysis = m.SubtitleAnalysis(
        size_bytes=1_000,
        size_class="small",
        text_sample="Vai-te embora, cara.",
    )
    result = m.classify_portuguese_variant(forced.analysis.text_sample)

    changes = m.apply_batch_language_variant_consensus(
        [forced],
        {forced.id: result},
        {"por": "pt-BR"},
    )

    assert forced.output_language == "pt-PT"
    assert changes == []


def test_french_variant_uses_known_canadian_vocabulary() -> None:
    result = m.classify_french_variant(
        "Passe au depanneur avec ton cellulaire. "
        "On ira magasiner en fin de semaine, puis au stationnement."
    )

    assert result["code"] == "fr-CA"


def test_french_variant_uses_known_france_vocabulary() -> None:
    result = m.classify_french_variant(
        "Prends ton telephone portable et gare la voiture au parking. "
        "On prendra le petit-dejeuner ce week-end."
    )

    assert result["code"] == "fr-FR"


def test_explicit_metadata_variant_votes_use_track_language_and_name() -> None:
    latin = subtitle_track(1, "es-419", "large")
    latin.original_name = "Spanish (Latin American)"
    latin.properties = {
        "language": "spa",
        "language_ietf": "es-419",
        "track_name": "Spanish (Latin American)",
    }
    sdh = subtitle_track(2, "es-ES", "large")
    sdh.original_name = "Spanish (Castilian) SDH"
    sdh.properties = {
        "language": "spa",
        "language_ietf": "es-ES",
        "track_name": "Spanish (Castilian) SDH",
        "flag_hearing_impaired": True,
    }

    assert m.explicit_metadata_variant_votes([latin, sdh]) == {"spa": {"es-419"}}


def test_sibling_metadata_consensus_can_fix_generic_spanish_special() -> None:
    special = subtitle_track(1, "spa", "large")
    special.analysis = m.SubtitleAnalysis(size_bytes=60_000, size_class="large")

    changes = m.apply_batch_language_variant_consensus(
        [special],
        {},
        {"spa": "es-419"},
    )

    assert special.output_language == "es-419"
    assert changes


def test_ordered_pgs_variants_skip_normal_forced_pair() -> None:
    normal = pgs_subtitle_track(1, size_bytes=4_000_000, display_events=900)
    forced = pgs_subtitle_track(2, size_bytes=120_000, size_class="small", display_events=12)

    m.apply_ordered_pgs_language_variants([normal, forced])

    assert normal.output_language == "por"
    assert forced.output_language == "por"


def test_ordered_pgs_variants_still_apply_to_two_full_tracks() -> None:
    first = pgs_subtitle_track(1, size_bytes=4_000_000, display_events=900)
    second = pgs_subtitle_track(2, size_bytes=3_800_000, display_events=880)

    m.apply_ordered_pgs_language_variants([first, second])

    assert first.output_language == "pt-BR"
    assert second.output_language == "pt-PT"


def test_ordered_pgs_variants_do_not_guess_spanish_variants_without_evidence() -> None:
    first = pgs_subtitle_track(1, language="spa", size_bytes=4_000_000, display_events=900)
    second = pgs_subtitle_track(2, language="spa", size_bytes=3_800_000, display_events=880)

    m.apply_ordered_pgs_language_variants([first, second])

    assert first.output_language == "spa"
    assert second.output_language == "spa"


def test_ordered_pgs_variants_do_not_guess_chinese_scripts_without_evidence() -> None:
    first = pgs_subtitle_track(1, language="chi", size_bytes=4_000_000, display_events=900)
    second = pgs_subtitle_track(2, language="chi", size_bytes=3_800_000, display_events=880)

    m.apply_ordered_pgs_language_variants([first, second])

    assert first.output_language == "chi"
    assert second.output_language == "chi"


def test_commentary_ocr_skips_normal_and_explicit_sdh_pgs() -> None:
    normal = pgs_subtitle_track(1, language="eng", size_bytes=4_000_000, display_events=900)
    sdh = pgs_subtitle_track(2, language="eng", size_bytes=3_900_000, display_events=900)
    sdh.original_name = "English (SDH)"

    assert not m.should_ocr_for_commentary_or_sdh_detection(normal, 4_000_000, 1)
    assert not m.should_ocr_for_commentary_or_sdh_detection(sdh, 4_000_000, 1)


def test_commentary_ocr_targets_unknown_full_size_extra_pgs() -> None:
    extra = pgs_subtitle_track(2, language="eng", size_bytes=3_900_000, display_events=900)

    assert m.should_ocr_for_commentary_or_sdh_detection(extra, 4_000_000, 1)


def test_explicit_pgs_variant_triggers_automatic_validation_ocr() -> None:
    spanish = pgs_subtitle_track(28, language="es-419", size_bytes=3_900_000, display_events=900)

    assert m.should_ocr_for_language_variant_detection(spanish, {"spa": 1})


def test_ambiguous_mandarin_pair_triggers_script_ocr() -> None:
    mandarin = pgs_subtitle_track(8, language="cmn", size_bytes=3_900_000, display_events=900)

    assert m.should_ocr_for_language_variant_detection(mandarin, {"chi": 2})


def test_short_variant_subtitle_inherits_single_full_anchor(tmp_path: Path) -> None:
    normal = subtitle_track(1, "por", "large")
    normal.analysis = m.SubtitleAnalysis(
        size_bytes=60_000,
        size_class="large",
        text_sample="Cadê meu celular? Estou falando com você.",
    )
    forced = subtitle_track(2, "por", "small")
    forced.analysis = m.SubtitleAnalysis(size_bytes=800, size_class="small")

    m.detect_language_variants(tmp_path / "movie.mkv", [normal, forced], tmp_path / "cache")

    assert normal.output_language == "pt-BR"
    assert forced.output_language == "pt-BR"


def test_short_variant_subtitle_overrides_explicit_conflicting_hint(tmp_path: Path) -> None:
    normal = subtitle_track(1, "por", "large")
    normal.analysis = m.SubtitleAnalysis(
        size_bytes=60_000,
        size_class="large",
        text_sample="Cadê meu celular? Estou falando com você.",
    )
    forced = subtitle_track(2, "pt-PT", "small")
    forced.original_name = "Portuguese (Iberian) Forced"
    forced.analysis = m.SubtitleAnalysis(size_bytes=800, size_class="small")

    m.detect_language_variants(tmp_path / "movie.mkv", [normal, forced], tmp_path / "cache")

    assert normal.output_language == "pt-BR"
    assert forced.output_language == "pt-BR"


def test_short_variant_subtitle_keeps_variant_when_multiple_full_anchors_exist(tmp_path: Path) -> None:
    brazilian = subtitle_track(1, "pt-BR", "large")
    brazilian.analysis = m.SubtitleAnalysis(size_bytes=60_000, size_class="large")
    iberian = subtitle_track(2, "pt-PT", "large")
    iberian.analysis = m.SubtitleAnalysis(size_bytes=58_000, size_class="large")
    forced = subtitle_track(3, "pt-PT", "small")
    forced.original_name = "Portuguese (Iberian) Forced"
    forced.analysis = m.SubtitleAnalysis(size_bytes=800, size_class="small")

    m.detect_language_variants(tmp_path / "movie.mkv", [brazilian, iberian, forced], tmp_path / "cache")

    assert forced.output_language == "pt-PT"


def test_output_suffix_and_dir(tmp_path: Path) -> None:
    input_path = tmp_path / "Movie.mkv"
    output_dir = tmp_path / "out"
    assert m.output_path_for(input_path, None, output_dir=output_dir, output_suffix="fixed") == output_dir / "Movie.fixed.mkv"


def test_output_suffix_preserves_mka_extension(tmp_path: Path) -> None:
    input_path = tmp_path / "Audio.mka"
    output_dir = tmp_path / "out"

    assert m.output_path_for(input_path, None, output_dir=output_dir, output_suffix="fixed") == output_dir / "Audio.fixed.mka"


def test_output_suffix_preserves_mks_extension(tmp_path: Path) -> None:
    input_path = tmp_path / "Subtitles.mks"
    output_dir = tmp_path / "out"

    assert m.output_path_for(input_path, None, output_dir=output_dir, output_suffix="fixed") == output_dir / "Subtitles.fixed.mks"


def test_collect_mkv_files_allows_explicit_sorted_root(tmp_path: Path) -> None:
    sorted_dir = tmp_path / "_sorted"
    season_dir = sorted_dir / "Season 1"
    season_dir.mkdir(parents=True)
    movie = season_dir / "Episode.mkv"
    movie.write_bytes(b"")

    files, root = m.collect_mkv_files(sorted_dir, recursive=True)

    assert files == [movie]
    assert root == sorted_dir


def test_collect_mkv_files_skips_nested_generated_dirs(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    wanted = source / "Episode.mkv"
    wanted.write_bytes(b"")
    sorted_dir = source / "_sorted"
    sorted_dir.mkdir()
    generated = sorted_dir / "Episode.fixed.mkv"
    generated.write_bytes(b"")

    files, root = m.collect_mkv_files(source, recursive=True)

    assert files == [wanted]
    assert root == source


def test_collect_mkv_files_accepts_mka_inputs(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    video = source / "Movie.mkv"
    audio = source / "Synced audio.mka"
    subtitles = source / "Subtitles.mks"
    ignored = source / "notes.txt"
    video.write_bytes(b"")
    audio.write_bytes(b"")
    subtitles.write_bytes(b"")
    ignored.write_text("hello", encoding="utf-8")

    files, root = m.collect_mkv_files(source, recursive=False)

    assert files == sorted([video, audio, subtitles])
    assert root == source
    assert m.collect_mkv_files(audio, recursive=False) == ([audio], None)
    assert m.collect_mkv_files(subtitles, recursive=False) == ([subtitles], None)


def test_collect_mkv_files_from_paths_single_folder_keeps_source_root(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    movie = source / "Movie.mkv"
    movie.write_bytes(b"")

    files, root = m.collect_mkv_files_from_paths([source], recursive=False)

    assert files == [movie]
    assert root == source


def test_collect_mkv_files_from_paths_dedupes_multiple_inputs(tmp_path: Path) -> None:
    source = tmp_path / "source"
    other = tmp_path / "other"
    source.mkdir()
    other.mkdir()
    first = source / "Movie.mkv"
    second = other / "Episode.mkv"
    first.write_bytes(b"")
    second.write_bytes(b"")

    files, root = m.collect_mkv_files_from_paths([first, source, other], recursive=False)

    assert files == [first, second]
    assert root is None


def test_empty_subtitle_is_dropped_by_default() -> None:
    empty = subtitle_track(1, "eng", "empty")
    normal = subtitle_track(2, "eng", "large")
    m.classify_subtitle_roles(
        subtitles=[empty, normal],
        audio_tracks=[],
        forced_subtitle_ids=set(),
        smart_sub_detection=True,
        drop_empty_subs=True,
    )
    assert empty.role == "empty"
    assert empty.drop is True
    assert "Forced Empty" not in empty.suggested_name


def test_sing_along_subtitles_are_never_forced_or_default() -> None:
    full_english = pgs_subtitle_track(1, "eng", size_bytes=30_000_000, display_events=1200)
    sing_along_english = pgs_subtitle_track(2, "eng", size_bytes=900_000, size_class="small", display_events=40)
    sing_along_english.original_name = "Sing-Along"
    sing_along_english.properties = {"forced_track": True}
    full_french = pgs_subtitle_track(3, "fre", size_bytes=28_000_000, display_events=1150)
    sing_along_french = pgs_subtitle_track(4, "fre", size_bytes=800_000, size_class="small", display_events=38)
    sing_along_french.original_name = "French Sing Along"
    subtitles = [full_english, sing_along_english, full_french, sing_along_french]

    m.classify_subtitle_roles(
        subtitles=subtitles,
        audio_tracks=[],
        forced_subtitle_ids=set(),
        smart_sub_detection=True,
        drop_empty_subs=True,
    )
    m.apply_default_flags([], [], subtitles)

    for track in (sing_along_english, sing_along_french):
        assert track.role == "singalong"
        assert track.forced is False
        assert track.default is False
        assert "(Forced)" not in track.suggested_name
    assert sing_along_english.suggested_name == "Sing-Along"
    assert sing_along_french.suggested_name == "French Sing Along"
    ordered = sorted(subtitles, key=m.subtitle_sort_key)
    assert ordered.index(sing_along_english) > ordered.index(full_french)
    assert m.subtitle_language_duplicate_key(sing_along_english) != m.subtitle_language_duplicate_key(full_english)


def test_sing_along_hint_matches_common_names() -> None:
    for name in ("Sing-Along", "sing along", "Singalong Songs", "Karaoke", "Lyrics", "Song lyrics"):
        track = subtitle_track(1)
        track.original_name = name
        assert m.detect_subtitle_role_hint(track) == "singalong", name
    for name in ("English", "Forced", "Singapore", "SDH"):
        track = subtitle_track(1)
        track.original_name = name
        assert m.detect_subtitle_role_hint(track) != "singalong", name


def test_mkvmerge_command_excludes_dropped_subtitles(tmp_path: Path) -> None:
    video = m.TrackInfo(
        id=0,
        type="video",
        codec="HEVC",
        codec_id="V_MPEGH/ISO/HEVC",
        language="und",
        output_language="und",
        language_name="Undetermined",
        original_name="",
        order=0,
        properties={},
    )
    kept = subtitle_track(1, "eng", "large")
    dropped = subtitle_track(2, "eng", "empty")
    kept.suggested_name = "English"
    dropped.suggested_name = "English"
    dropped.drop = True
    command = m.build_mkvmerge_command(
        mkvmerge=Path("mkvmerge"),
        input_path=tmp_path / "in.mkv",
        output_path=tmp_path / "out.mkv",
        videos=[video],
        audio_tracks=[],
        subtitles=[kept, dropped],
    )
    assert command[:3] == ["mkvmerge", "--ui-language", m.MKVTOOLNIX_UI_LANGUAGE]
    assert "--subtitle-tracks" in command
    assert command[command.index("--subtitle-tracks") + 1] == "1"
    assert "2:English" not in command


def test_mkvmerge_command_excludes_dropped_audio(tmp_path: Path) -> None:
    kept = audio_track(1, "eng")
    dropped = audio_track(2, "por")
    kept.suggested_name = "English - DTS-HD MA 5.1"
    dropped.suggested_name = "Portuguese - DTS-HD MA 5.1"
    dropped.drop = True

    command = m.build_mkvmerge_command(
        mkvmerge=Path("mkvmerge"),
        input_path=tmp_path / "in.mkv",
        output_path=tmp_path / "out.mkv",
        videos=[video_track(0)],
        audio_tracks=[kept, dropped],
        subtitles=[],
    )

    assert "--audio-tracks" in command
    assert command[command.index("--audio-tracks") + 1] == "1"
    assert "2:Portuguese - DTS-HD MA 5.1" not in command
    assert command[command.index("--track-order") + 1] == "0:0,0:1"


def test_track_selection_overrides_can_drop_audio_by_source() -> None:
    first = audio_track(1, "eng")
    second = audio_track(1, "por")
    second.source_index = 1

    m.apply_track_selection_overrides(
        [],
        [first, second],
        [],
        {
            m.track_selection_key_for_track(first): True,
            m.track_selection_key_for_track(second): False,
        },
    )

    assert first.drop is False
    assert second.drop is True


def test_parse_track_delay_overrides() -> None:
    assert m.parse_track_delay_overrides("1: 150, 2:-250 3=0", "--audio-delays") == {
        1: 150,
        2: -250,
        3: 0,
    }


def test_parse_track_delay_overrides_accepts_linear_stretch() -> None:
    overrides = m.parse_track_delay_overrides("1:+69,1.001004, 2:-250", "--audio-delays")

    assert overrides[1].delay_ms == 69
    assert overrides[1].stretch_factor == 1.001004
    assert overrides[2] == -250


def test_parse_track_delay_overrides_rejects_bad_input() -> None:
    try:
        m.parse_track_delay_overrides("1:+abc", "--audio-delays")
    except m.OrganizerError as error:
        assert "Invalid delay override" in str(error)
    else:
        raise AssertionError("Expected OrganizerError")


def test_parse_track_delay_overrides_accepts_file_specific_keys_and_ratios() -> None:
    overrides = m.parse_track_delay_overrides("1:2:-1200,1001/1000, 1:3:+40, 4:10", "--audio-delays")

    assert overrides[(1, 2)].delay_ms == -1200
    assert overrides[(1, 2)].stretch_factor == 1001 / 1000
    assert overrides[(1, 3)] == 40
    assert overrides[4] == 10


def test_track_delay_overrides_only_touch_the_requested_merge_source() -> None:
    remux_audio = audio_track(1)
    dub_audio = audio_track(1, "por", "E-AC-3", "A_EAC3")
    dub_audio.source_index = 1
    remux_subtitle = subtitle_track(2)
    dub_subtitle = subtitle_track(2, "por")
    dub_subtitle.source_index = 1

    m.apply_track_delay_overrides(
        [remux_audio, dub_audio],
        [remux_subtitle, dub_subtitle],
        {(1, 1): m.TrackSyncCorrection(-1200, 1.001)},
        {(1, 2): m.TrackSyncCorrection(-1200, 1.001)},
    )

    assert remux_audio.delay_ms == 0
    assert remux_audio.sync_stretch_factor is None
    assert remux_subtitle.delay_ms == 0
    assert dub_audio.delay_ms == -1200
    assert dub_audio.sync_stretch_factor == 1.001
    assert dub_subtitle.delay_ms == -1200


def test_track_delay_overrides_reject_plain_ids_shared_by_merge_sources() -> None:
    remux_audio = audio_track(1)
    dub_audio = audio_track(1, "por")
    dub_audio.source_index = 1

    try:
        m.apply_track_delay_overrides([remux_audio, dub_audio], [], {1: 100}, {})
    except m.OrganizerError as error:
        assert "more than one input file" in str(error)
    else:
        raise AssertionError("Expected OrganizerError")
    assert remux_audio.delay_ms == 0
    assert dub_audio.delay_ms == 0


def test_track_delay_overrides_accept_plain_id_unique_to_one_merge_source() -> None:
    remux_audio = audio_track(1)
    dub_audio = audio_track(4, "por")
    dub_audio.source_index = 1

    m.apply_track_delay_overrides([remux_audio, dub_audio], [], {4: 250}, {})

    assert remux_audio.delay_ms == 0
    assert dub_audio.delay_ms == 250


def test_mkvmerge_command_places_merge_sync_before_the_dub_file(tmp_path: Path) -> None:
    remux_audio = audio_track(1)
    remux_audio.suggested_name = "TrueHD Atmos 7.1"
    dub_audio = audio_track(1, "por", "E-AC-3", "A_EAC3")
    dub_audio.source_index = 1
    dub_audio.order = 100001
    dub_audio.suggested_name = "Portuguese E-AC-3 5.1"
    m.apply_track_delay_overrides(
        [remux_audio, dub_audio],
        [],
        {(1, 1): m.TrackSyncCorrection(-1200, 1.001)},
        {},
    )

    remux_path = tmp_path / "remux.mkv"
    dubs_path = tmp_path / "dubs.mkv"
    command = m.build_mkvmerge_command(
        mkvmerge=Path("mkvmerge"),
        input_path=[remux_path, dubs_path],
        output_path=tmp_path / "out.mkv",
        videos=[video_track(0)],
        audio_tracks=[remux_audio, dub_audio],
        subtitles=[],
    )

    sync_positions = [index for index, value in enumerate(command) if value == "--sync"]
    assert [command[index + 1] for index in sync_positions] == ["1:-1200,1.001"]
    assert command.index(str(remux_path)) < sync_positions[0] < command.index(str(dubs_path))
    no_chapters = [index for index, value in enumerate(command) if value == "--no-chapters"]
    assert len(no_chapters) == 1
    assert command.index(str(remux_path)) < no_chapters[0] < command.index(str(dubs_path))


def test_mkvmerge_command_applies_audio_and_subtitle_delays(tmp_path: Path) -> None:
    audio = audio_track(1)
    subtitle = subtitle_track(2, "eng", "large")
    audio.suggested_name = "DTS-HD MA 5.1"
    subtitle.suggested_name = "English"
    audio.delay_ms = 150
    subtitle.delay_ms = -250

    command = m.build_mkvmerge_command(
        mkvmerge=Path("mkvmerge"),
        input_path=tmp_path / "in.mkv",
        output_path=tmp_path / "out.mkv",
        videos=[video_track(0)],
        audio_tracks=[audio],
        subtitles=[subtitle],
    )

    sync_values = [
        command[index + 1]
        for index, value in enumerate(command)
        if value == "--sync"
    ]
    assert "1:150" in sync_values
    assert "2:-250" in sync_values


def test_mkvmerge_command_applies_linear_sync_stretch(tmp_path: Path) -> None:
    audio = audio_track(1)
    audio.suggested_name = "E-AC-3 5.1"
    audio.delay_ms = 69
    audio.sync_stretch_factor = 1.001004

    command = m.build_mkvmerge_command(
        mkvmerge=Path("mkvmerge"),
        input_path=tmp_path / "in.mkv",
        output_path=tmp_path / "out.mkv",
        videos=[],
        audio_tracks=[audio],
        subtitles=[],
    )

    sync_values = [
        command[index + 1]
        for index, value in enumerate(command)
        if value == "--sync"
    ]
    assert "1:69,1.001004" in sync_values


def test_mkvmerge_command_disables_track_statistics_tags_by_default(tmp_path: Path) -> None:
    input_path = tmp_path / "in.mkv"
    command = m.build_mkvmerge_command(
        mkvmerge=Path("mkvmerge"),
        input_path=input_path,
        output_path=tmp_path / "out.mkv",
        videos=[video_track(0)],
        audio_tracks=[],
        subtitles=[],
    )

    assert "--disable-track-statistics-tags" in command
    assert "--no-track-tags" in command
    assert command.index("--no-track-tags") < command.index(str(input_path))


def test_mkvmerge_command_can_write_track_statistics_tags(tmp_path: Path) -> None:
    command = m.build_mkvmerge_command(
        mkvmerge=Path("mkvmerge"),
        input_path=tmp_path / "in.mkv",
        output_path=tmp_path / "out.mkv",
        videos=[video_track(0)],
        audio_tracks=[],
        subtitles=[],
        disable_track_statistics_tags=False,
    )

    assert "--disable-track-statistics-tags" not in command
    assert "--no-track-tags" not in command


def test_verify_output_plan_accepts_matching_metadata(tmp_path: Path) -> None:
    video = video_track(0)
    audio = audio_track(1, "eng")
    subtitle = subtitle_track(2, "pt-PT")
    audio.suggested_name = "English - DTS-HD MA 5.1"
    audio.default = True
    audio.delay_ms = 150
    subtitle.suggested_name = "Portuguese (Iberian) SDH"
    subtitle.role = "sdh"

    command = m.build_mkvmerge_command(
        mkvmerge=Path("mkvmerge"),
        input_path=tmp_path / "in.mkv",
        output_path=tmp_path / "out.mkv",
        videos=[video],
        audio_tracks=[audio],
        subtitles=[subtitle],
    )
    metadata = {
        "track_tags": [],
        "tracks": [
            {
                "id": 0,
                "type": "video",
                "codec": "HEVC",
                "properties": {"language": "und", "default_track": False},
            },
            {
                "id": 1,
                "type": "audio",
                "codec": "DTS-HD Master Audio",
                "properties": {
                    "language": "eng",
                    "language_ietf": "en",
                    "track_name": "English - DTS-HD MA 5.1",
                    "default_track": True,
                    "flag_commentary": False,
                },
            },
            {
                "id": 2,
                "type": "subtitles",
                "codec": "SubRip/SRT",
                "properties": {
                    "language": "por",
                    "language_ietf": "pt-PT",
                    "track_name": "Portuguese (Iberian) SDH",
                    "default_track": False,
                    "forced_track": False,
                    "flag_hearing_impaired": True,
                    "flag_commentary": False,
                },
            },
        ],
    }

    verification = m.verify_output_plan_from_metadata(
        metadata,
        command,
        [video],
        [audio],
        [subtitle],
    )

    assert verification["status"] == "ok"
    assert verification["errors"] == []
    assert verification["output_tracks"] == 3


def test_verify_output_plan_detects_track_tags_and_mismatches(tmp_path: Path) -> None:
    audio = audio_track(1, "eng")
    audio.suggested_name = "English - DTS-HD MA 5.1"
    command = m.build_mkvmerge_command(
        mkvmerge=Path("mkvmerge"),
        input_path=tmp_path / "in.mkv",
        output_path=tmp_path / "out.mkv",
        videos=[],
        audio_tracks=[audio],
        subtitles=[],
    )
    metadata = {
        "track_tags": [{"track_id": 0, "num_entries": 1}],
        "tracks": [
            {
                "id": 0,
                "type": "audio",
                "codec": "DTS-HD Master Audio",
                "properties": {
                    "language": "por",
                    "track_name": "Portuguese - DTS-HD MA 5.1",
                    "default_track": False,
                    "tag_duration": "00:01:00.000000000",
                },
            }
        ],
    }

    verification = m.verify_output_plan_from_metadata(metadata, command, [], [audio], [])

    assert verification["status"] == "failed"
    assert any("language mismatch" in error for error in verification["errors"])
    assert any("Output still contains track tags" in error for error in verification["errors"])
    assert verification["track_tag_entries"] == 1
    assert verification["track_tag_properties"] == 1
    assert m.report_counts_as_failure({"status": "verification-failed"})


def test_plan_summary_explains_key_preview_changes() -> None:
    audio = audio_track(1, "eng", original_name="Old English")
    audio.output_language = "pt-PT"
    audio.language_name = m.language_display_name("pt-PT")
    audio.suggested_name = "Portuguese (Iberian) - DTS-HD MA 5.1"
    audio.default = True
    audio.delay_ms = 150

    commentary = audio_track(2, "eng", original_name="Commentary by Director")
    commentary.suggested_name = commentary.original_name

    sdh = subtitle_track(3, "eng")
    sdh.suggested_name = "English (SDH)"
    sdh.role = "sdh"
    sdh.role_reason = "SDH score 80"

    duplicate = subtitle_track(4, "eng")
    duplicate.duplicate_group = "sub-eng"
    duplicate.duplicate_of_id = sdh.id
    duplicate.duplicate_reason = "Same language and preferred codec"

    dropped = subtitle_track(5, "eng", "empty")
    dropped.drop = True
    dropped.role = "empty"
    dropped.role_reason = "empty subtitle"

    summary = m.plan_summary_for_tracks([], [audio, commentary], [sdh, duplicate, dropped])
    messages = "\n".join(item["message"] for item in summary["items"])

    assert summary["counts"]["language"] == 1
    assert summary["counts"]["name"] == 2
    assert summary["counts"]["flag"] == 1
    assert summary["counts"]["role"] == 2
    assert summary["counts"]["delay"] == 1
    assert summary["counts"]["duplicate"] == 1
    assert summary["counts"]["drop"] == 1
    assert "Apply delay" in messages
    assert "Flag subtitle 4 English as a possible duplicate" in messages
    assert "Remove subtitle 5 English" in messages
    assert "Mark audio 2 English as commentary audio" in messages
    assert summary["included_tracks"] == 4
    assert summary["dropped_tracks"] == 1


def test_file_report_data_includes_plan_summary(tmp_path: Path) -> None:
    audio = audio_track(1, "eng")
    audio.delay_ms = -250

    report = m.file_report_data(
        tmp_path / "in.mkv",
        tmp_path / "out.mkv",
        "dry-run",
        audio_tracks=[audio],
    )

    assert report["plan_summary"]["counts"]["delay"] == 1


def test_merge_output_path_defaults_to_merged_suffix(tmp_path: Path) -> None:
    first = tmp_path / "main.mkv"
    second = tmp_path / "extra.mkv"

    assert m.merge_output_path_for([first, second]) == tmp_path / "_sorted" / "main.merged.mkv"
    assert m.merge_output_path_for([first, second], output_suffix="hybrid") == tmp_path / "_sorted" / "main.hybrid.mkv"


def test_merge_output_path_handles_mka_sources(tmp_path: Path) -> None:
    synced_audio = tmp_path / "synced.mka"
    movie = tmp_path / "movie.mkv"
    commentary = tmp_path / "commentary.mka"
    subtitles = tmp_path / "subtitles.mks"

    assert m.merge_output_path_for([synced_audio, movie]) == tmp_path / "_sorted" / "movie.merged.mkv"
    assert m.merge_output_path_for([synced_audio, commentary]) == tmp_path / "_sorted" / "synced.merged.mka"
    assert m.merge_output_path_for([subtitles]) == tmp_path / "_sorted" / "subtitles.merged.mks"
    assert m.merge_output_path_for([subtitles, synced_audio]) == tmp_path / "_sorted" / "synced.merged.mka"


def test_mkvmerge_command_can_merge_multiple_sources(tmp_path: Path) -> None:
    first_input = tmp_path / "main.mkv"
    second_input = tmp_path / "extra.mkv"
    main_video = video_track(0)
    main_audio = audio_track(1)
    extra_video = video_track(0)
    extra_audio = audio_track(1, "por")

    for track in [main_video, main_audio]:
        track.source_index = 0
        track.source_name = first_input.name
    for track in [extra_video, extra_audio]:
        track.source_index = 1
        track.source_name = second_input.name
    extra_video.drop = True
    main_audio.suggested_name = "English - DTS-HD MA 5.1"
    extra_audio.suggested_name = "Portuguese - DTS-HD MA 5.1"

    command = m.build_mkvmerge_command(
        mkvmerge=Path("mkvmerge"),
        input_path=[first_input, second_input],
        output_path=tmp_path / "out.mkv",
        videos=[main_video, extra_video],
        audio_tracks=[main_audio, extra_audio],
        subtitles=[],
    )

    assert str(first_input) in command
    assert str(second_input) in command
    assert command.count("--no-track-tags") == 2
    assert command.index("--no-track-tags") < command.index(str(first_input))
    second_tag_index = command.index("--no-track-tags", command.index(str(first_input)) + 1)
    assert second_tag_index < command.index(str(second_input))
    assert "--no-video" in command
    assert command[command.index("--track-order") + 1] == "0:0,0:1,1:1"


def test_ordered_tracks_respects_manual_track_order() -> None:
    video = video_track(0)
    english = audio_track(1, "eng")
    portuguese = audio_track(2, "por")
    subtitle = subtitle_track(3, "eng")

    manual_order = [
        m.track_selection_key_for_track(subtitle),
        m.track_selection_key_for_track(video),
        m.track_selection_key_for_track(portuguese),
        m.track_selection_key_for_track(english),
    ]

    ordered = m.ordered_tracks(
        [video],
        [english, portuguese],
        [subtitle],
        track_order_overrides=manual_order,
    )

    assert [(track.type, track.id) for track in ordered] == [
        ("subtitles", 3),
        ("video", 0),
        ("audio", 2),
        ("audio", 1),
    ]


def test_mkvmerge_command_uses_manual_track_order_across_sources(tmp_path: Path) -> None:
    first_input = tmp_path / "main.mkv"
    second_input = tmp_path / "extra.mka"
    main_video = video_track(0)
    main_audio = audio_track(1, "eng")
    extra_audio = audio_track(1, "por")

    for track in [main_video, main_audio]:
        track.source_index = 0
        track.source_name = first_input.name
    extra_audio.source_index = 1
    extra_audio.source_name = second_input.name
    main_audio.suggested_name = "English - DTS-HD MA 5.1"
    extra_audio.suggested_name = "Portuguese - DTS-HD MA 5.1"

    command = m.build_mkvmerge_command(
        mkvmerge=Path("mkvmerge"),
        input_path=[first_input, second_input],
        output_path=tmp_path / "out.mkv",
        videos=[main_video],
        audio_tracks=[main_audio, extra_audio],
        subtitles=[],
        track_order_overrides=[
            m.track_selection_key_for_track(extra_audio),
            m.track_selection_key_for_track(main_video),
            m.track_selection_key_for_track(main_audio),
        ],
    )

    assert command[command.index("--track-order") + 1] == "1:1,0:0,0:1"


def test_track_delay_overrides_validate_track_type() -> None:
    audio = audio_track(1)
    subtitle = subtitle_track(2)

    m.apply_track_delay_overrides([audio], [subtitle], {1: 100}, {2: -100})
    assert audio.delay_ms == 100
    assert subtitle.delay_ms == -100

    try:
        m.apply_track_delay_overrides([audio], [subtitle], {2: 100}, {})
    except m.OrganizerError as error:
        assert "audio tracks" in str(error)
    else:
        raise AssertionError("Expected OrganizerError")


def test_metadata_edit_plan_rejects_track_delays() -> None:
    audio = audio_track(1)
    audio.delay_ms = 120

    plan = m.metadata_edit_plan([video_track(0)], [audio], [])

    assert plan.can_edit is False
    assert plan.reason == "track delays require remux"


def test_metadata_edit_plan_allows_metadata_only_language_and_name_change(tmp_path: Path) -> None:
    video = m.TrackInfo(
        id=0,
        type="video",
        codec="HEVC",
        codec_id="V_MPEGH/ISO/HEVC",
        language="eng",
        output_language="eng",
        language_name="English",
        original_name="",
        order=0,
        properties={"number": 1, "language": "eng", "language_ietf": "en", "default_track": True},
        default=True,
    )
    audio = m.TrackInfo(
        id=1,
        type="audio",
        codec="DTS-HD Master Audio",
        codec_id="A_DTS",
        language="eng",
        output_language="eng",
        language_name="English",
        original_name="DTS-HD MA 5.1",
        order=1,
        properties={
            "number": 2,
            "language": "eng",
            "language_ietf": "en",
            "track_name": "DTS-HD MA 5.1",
            "default_track": True,
        },
        default=True,
    )
    audio.suggested_name = "DTS-HD MA 5.1"
    subtitle = subtitle_track(2, "es-ES")
    subtitle.order = 2
    subtitle.properties = {
        "number": 3,
        "language": "spa",
        "language_ietf": "es-ES",
        "track_name": "Spanish (Castilian)",
        "default_track": False,
        "forced_track": False,
    }
    subtitle.original_name = "Spanish (Castilian)"
    subtitle.output_language = "es-419"
    subtitle.language_name = m.language_display_name("es-419")
    subtitle.suggested_name = "Spanish (Latin American)"

    plan = m.metadata_edit_plan([video], [audio], [subtitle])
    command = m.build_mkvpropedit_command(Path("mkvpropedit"), tmp_path / "movie.mkv", plan.edits)

    assert plan.can_edit is True
    assert len(plan.edits) == 1
    assert plan.edits[0].properties["language-ietf"] == "es-419"
    assert plan.edits[0].properties["name"] == "Spanish (Latin American)"
    assert command[:3] == ["mkvpropedit", "--ui-language", m.MKVTOOLNIX_UI_LANGUAGE]
    assert "--edit" in command
    assert "track:@3" in command
    assert "language-ietf=es-419" in command


def test_metadata_edit_plan_rejects_dropped_subtitle() -> None:
    normal = subtitle_track(1, "eng")
    normal.properties = {"number": 1, "language": "eng", "language_ietf": "en"}
    dropped = subtitle_track(2, "eng", "empty")
    dropped.properties = {"number": 2, "language": "eng", "language_ietf": "en"}
    dropped.drop = True

    plan = m.metadata_edit_plan([], [], [normal, dropped])

    assert plan.can_edit is False
    assert "removed" in plan.reason


def test_english_forced_subtitle_is_first_and_only_default() -> None:
    english_normal = subtitle_track(1, "eng")
    portuguese_forced = subtitle_track(2, "por")
    english_forced = subtitle_track(3, "eng")
    portuguese_forced.role = "forced"
    portuguese_forced.forced = True
    english_forced.role = "forced"
    english_forced.forced = True

    subtitles = [english_normal, portuguese_forced, english_forced]
    m.apply_default_flags([], [], subtitles)

    assert sorted(subtitles, key=m.subtitle_sort_key)[0] is english_forced
    assert english_forced.default is True
    assert english_normal.default is False
    assert portuguese_forced.default is False


def test_no_default_subtitle_without_english_forced() -> None:
    english_normal = subtitle_track(1, "eng")
    portuguese_forced = subtitle_track(2, "por")
    portuguese_forced.role = "forced"
    portuguese_forced.forced = True

    subtitles = [english_normal, portuguese_forced]
    m.apply_default_flags([], [], subtitles)

    assert all(track.default is False for track in subtitles)


def test_ordered_tracks_puts_default_audio_first() -> None:
    video = video_track(0)
    catalan = audio_track(1, "cat")
    taiwan = audio_track(2, "zh-TW")
    english = audio_track(6, "eng")
    audio_tracks = [catalan, taiwan, english]

    m.apply_default_flags([video], audio_tracks, [])

    assert english.default is True
    assert [track.id for track in m.ordered_tracks([video], audio_tracks, [])] == [0, 6, 1, 2]


def test_default_audio_ignores_dropped_tracks() -> None:
    video = video_track(0)
    english = audio_track(1, "eng")
    portuguese = audio_track(2, "por")
    english.drop = True

    m.apply_default_flags([video], [english, portuguese], [])

    assert english.default is False
    assert portuguese.default is True
    assert [track.id for track in m.ordered_tracks([video], [english, portuguese], [])] == [0, 2]


def test_preferred_audio_can_be_first_among_non_english_without_being_default() -> None:
    video = video_track(0)
    english = audio_track(1, "eng")
    spanish = audio_track(2, "spa")
    portuguese = audio_track(3, "pt-PT")

    m.apply_default_flags(
        [video],
        [english, spanish, portuguese],
        [],
        preferred_language="pt-PT",
        preferred_audio_default=False,
    )

    ordered = m.ordered_tracks(
        [video],
        [english, spanish, portuguese],
        [],
        preferred_language="pt-PT",
        preferred_audio_first=True,
    )

    assert english.default is True
    assert portuguese.default is False
    assert [track.id for track in ordered] == [0, 1, 3, 2]


def test_default_audio_order_keeps_commentary_after_main_audio() -> None:
    video = video_track(0)
    english = audio_track(1, "eng")
    english_commentary = audio_track(2, "eng", codec="AC-3", codec_id="A_AC3", channels=2)
    portuguese = audio_track(3, "pt-PT")
    spanish = audio_track(4, "spa")
    english_commentary.role = "commentary"
    portuguese.default = True

    ordered = m.ordered_tracks(
        [video],
        [portuguese, spanish, english_commentary, english],
        [],
        "regional",
        preferred_language="pt-PT",
        preferred_audio_first=True,
    )

    assert [track.id for track in ordered] == [0, 1, 3, 4, 2]


def test_preferred_language_variant_matches_generic_but_not_conflicting_variant() -> None:
    iberian = audio_track(1, "pt-PT")
    brazilian = audio_track(2, "pt-BR")
    generic = audio_track(3, "por")
    generic_brazilian_name = audio_track(4, "por", original_name="Portuguese (Brazilian)")

    assert m.track_matches_preferred_language(iberian, "pt-PT")
    assert not m.track_matches_preferred_language(brazilian, "pt-PT")
    assert m.track_matches_preferred_language(generic, "pt-PT")
    assert not m.track_matches_preferred_language(generic_brazilian_name, "pt-PT")
    assert m.track_matches_preferred_language(iberian, "por")
    assert m.track_matches_preferred_language(brazilian, "por")


def test_preferred_audio_can_be_default_when_requested() -> None:
    english = audio_track(1, "eng")
    portuguese = audio_track(2, "pt-PT")

    m.apply_default_flags(
        [video_track(0)],
        [english, portuguese],
        [],
        preferred_language="pt-PT",
        preferred_audio_default=True,
    )

    assert english.default is False
    assert portuguese.default is True


def test_preferred_forced_subtitle_is_first_and_default() -> None:
    english_forced = subtitle_track(1, "eng")
    portuguese_forced = subtitle_track(2, "pt-PT")
    english_normal = subtitle_track(3, "eng")
    for track in [english_forced, portuguese_forced]:
        track.role = "forced"
        track.forced = True

    subtitles = [english_forced, portuguese_forced, english_normal]

    m.apply_default_flags(
        [],
        [],
        subtitles,
        preferred_language="pt-PT",
        preferred_forced_subtitle_default=True,
    )

    ordered = sorted(
        subtitles,
        key=lambda track: m.subtitle_sort_key(
            track,
            preferred_language="pt-PT",
            preferred_forced_subtitle_default=True,
        ),
    )

    assert ordered[0] is portuguese_forced
    assert portuguese_forced.default is True
    assert english_forced.default is False


def test_preferred_subtitles_can_be_first_without_changing_default() -> None:
    video = video_track(0)
    english_audio = audio_track(1, "eng")
    english_subtitle = subtitle_track(2, "eng")
    portuguese_subtitle = subtitle_track(3, "por")

    m.apply_default_flags([video], [english_audio], [english_subtitle, portuguese_subtitle])

    ordered = m.ordered_tracks(
        [video],
        [english_audio],
        [english_subtitle, portuguese_subtitle],
        preferred_language="pt-PT",
        preferred_subtitle_first=True,
    )

    assert [track.id for track in ordered] == [0, 1, 3, 2]
    assert english_subtitle.default is False
    assert portuguese_subtitle.default is False


def test_duplicate_audio_detection_marks_source_and_leader() -> None:
    first = audio_track(1, "eng", codec="AC-3", codec_id="A_AC3", channels=6)
    second = audio_track(2, "eng", codec="AC-3", codec_id="A_AC3", channels=6)
    stereo = audio_track(3, "eng", codec="AC-3", codec_id="A_AC3", channels=2)

    m.detect_duplicate_tracks(Path("source-a.mkv"), [first, second, stereo], [])

    assert first.duplicate_group
    assert first.duplicate_of_id is None
    assert second.duplicate_of_id == first.id
    assert first.duplicate_member_ids == [1, 2]
    assert "source-a.mkv" in second.duplicate_reason
    assert not stereo.duplicate_group


def test_duplicate_subtitle_detection_keeps_forced_separate() -> None:
    first = subtitle_track(4, "eng")
    second = subtitle_track(5, "eng")
    forced = subtitle_track(6, "eng")
    forced.role = "forced"
    forced.forced = True

    m.detect_duplicate_tracks(Path("source-b.mkv"), [], [first, second, forced])

    assert first.duplicate_group
    assert second.duplicate_of_id == first.id
    assert "source-b.mkv" in first.duplicate_reason
    assert not forced.duplicate_group


def test_duplicate_subtitle_detection_keeps_language_variants_separate() -> None:
    castilian = subtitle_track(35, "es-ES", "small")
    latin_american = subtitle_track(36, "es-419", "small")
    for track in [castilian, latin_american]:
        track.role = "forced"
        track.forced = True
        track.output_language = "spa"

    m.detect_duplicate_tracks(Path("atlantis.mkv"), [], [castilian, latin_american])

    assert not castilian.duplicate_group
    assert not latin_american.duplicate_group


def test_subtitle_language_duplicate_detection_prefers_ass_then_pgs_then_srt() -> None:
    srt = subtitle_track(3, "eng")
    pgs = subtitle_track(5, "eng")
    pgs.codec = "HDMV PGS"
    pgs.codec_id = "S_HDMV/PGS"
    ass = subtitle_track(7, "eng")
    ass.codec = "SubStation Alpha"
    ass.codec_id = "S_TEXT/ASS"
    forced = subtitle_track(9, "eng")
    forced.role = "forced"
    forced.forced = True

    m.detect_duplicate_tracks(
        Path("source-c.mkv"),
        [],
        [srt, pgs, ass, forced],
        detect_exact_duplicates=False,
        detect_subtitle_language_duplicates=True,
    )

    assert ass.duplicate_group
    assert ass.duplicate_of_id is None
    assert pgs.duplicate_of_id == ass.id
    assert srt.duplicate_of_id == ass.id
    assert ass.duplicate_member_ids == [3, 5, 7]
    assert "ASS > PGS > SRT" in srt.duplicate_reason
    assert not forced.duplicate_group


def test_subtitle_language_duplicate_detection_is_opt_in() -> None:
    srt = subtitle_track(3, "eng")
    pgs = subtitle_track(5, "eng")
    pgs.codec = "HDMV PGS"
    pgs.codec_id = "S_HDMV/PGS"

    m.detect_duplicate_tracks(Path("source-d.mkv"), [], [srt, pgs])

    assert not srt.duplicate_group
    assert not pgs.duplicate_group


def test_subtitle_language_duplicate_detection_keeps_english_sdh_with_normal() -> None:
    normal = subtitle_track(1, "eng")
    sdh = subtitle_track(2, "eng")
    sdh.role = "sdh"

    m.detect_duplicate_tracks(
        Path("source-e.mkv"),
        [],
        [normal, sdh],
        detect_exact_duplicates=False,
        detect_subtitle_language_duplicates=True,
    )

    assert not normal.duplicate_group
    assert not sdh.duplicate_group


def test_subtitle_language_duplicate_detection_prefers_non_english_non_sdh() -> None:
    sdh = subtitle_track(1, "pt-PT")
    sdh.role = "sdh"
    normal = subtitle_track(2, "pt-PT")

    m.detect_duplicate_tracks(
        Path("source-f.mkv"),
        [],
        [sdh, normal],
        detect_exact_duplicates=False,
        detect_subtitle_language_duplicates=True,
    )

    assert normal.duplicate_group
    assert normal.duplicate_of_id is None
    assert sdh.duplicate_of_id == normal.id


def test_subtitle_language_duplicate_detection_collapses_generic_default_variants() -> None:
    generic_spanish = subtitle_track(4, "es")
    castilian = subtitle_track(5, "es-ES")
    latin_american = subtitle_track(6, "es-419")
    generic_french = subtitle_track(7, "fr")
    parisian = subtitle_track(8, "fr-FR")
    canadian = subtitle_track(9, "fr-CA")

    m.detect_duplicate_tracks(
        Path("source-g.mkv"),
        [],
        [generic_spanish, castilian, latin_american, generic_french, parisian, canadian],
        detect_exact_duplicates=False,
        detect_subtitle_language_duplicates=True,
    )

    assert castilian.duplicate_group
    assert generic_spanish.duplicate_of_id == castilian.id
    assert not latin_american.duplicate_group
    assert parisian.duplicate_group
    assert generic_french.duplicate_of_id == parisian.id
    assert not canadian.duplicate_group


def test_subtitle_language_duplicate_detection_flags_regional_probables() -> None:
    generic_dutch = pgs_subtitle_track(10, "dut")
    flemish = subtitle_track(36, "nl-BE")
    flemish.role = "sdh"
    generic_norwegian = pgs_subtitle_track(13, "nor")
    bokmal = subtitle_track(39, "nob")

    m.detect_duplicate_tracks(
        Path("mulan.mkv"),
        [],
        [generic_dutch, flemish, generic_norwegian, bokmal],
        detect_exact_duplicates=False,
        detect_subtitle_language_duplicates=True,
    )

    assert not generic_dutch.duplicate_group
    assert not flemish.duplicate_group
    assert generic_dutch.probable_duplicate_group
    assert flemish.probable_duplicate_group == generic_dutch.probable_duplicate_group
    assert "generic and regional" in flemish.probable_duplicate_reason
    assert not generic_dutch.drop
    assert not flemish.drop

    assert not generic_norwegian.duplicate_group
    assert not bokmal.duplicate_group
    assert generic_norwegian.probable_duplicate_group
    assert bokmal.probable_duplicate_group == generic_norwegian.probable_duplicate_group


def test_duplicate_drop_policy_drops_marked_members_only() -> None:
    first = audio_track(1, "eng")
    second = audio_track(2, "eng")

    m.detect_duplicate_tracks(Path("source-a.mkv"), [first, second], [])
    m.apply_duplicate_drop_policy([first, second], [], drop_duplicates=True)

    assert not first.drop
    assert second.drop


def test_probable_duplicate_drop_policy_drops_probable_members_only() -> None:
    generic_dutch = pgs_subtitle_track(10, "dut")
    flemish = subtitle_track(36, "nl-BE")
    flemish.role = "sdh"

    m.detect_duplicate_tracks(
        Path("mulan.mkv"),
        [],
        [generic_dutch, flemish],
        detect_exact_duplicates=False,
        detect_subtitle_language_duplicates=True,
    )
    m.apply_duplicate_drop_policy(
        [],
        [generic_dutch, flemish],
        drop_probable_duplicates=True,
    )

    assert not generic_dutch.drop
    assert flemish.drop


def test_plan_summary_includes_regional_duplicate_warnings() -> None:
    generic_dutch = subtitle_track(10, "dut")
    flemish = subtitle_track(36, "nl-BE")

    m.detect_duplicate_tracks(
        Path("mulan.mkv"),
        [],
        [generic_dutch, flemish],
        detect_exact_duplicates=False,
        detect_subtitle_language_duplicates=True,
    )

    summary = m.plan_summary_for_tracks([], [], [generic_dutch, flemish])
    messages = [item["message"] for item in summary["items"]]

    assert summary["counts"]["regional_duplicate"] == 2
    assert any("possible regional duplicate group" in message for message in messages)
    assert any("possible regional duplicate" in message for message in messages)


def test_ordered_tracks_can_group_audio_by_region() -> None:
    video = video_track(0)
    cantonese = audio_track(1, "yue")
    catalan = audio_track(2, "cat")
    arabic = audio_track(3, "ara")
    taiwan = audio_track(4, "zh-TW")
    spanish = audio_track(5, "spa")
    english = audio_track(6, "eng")
    audio_tracks = [cantonese, catalan, arabic, taiwan, spanish, english]

    m.apply_default_flags([video], audio_tracks, [], "regional")

    assert english.default is True
    assert [track.id for track in m.ordered_tracks([video], audio_tracks, [], "regional")] == [0, 6, 5, 2, 1, 4, 3]


def test_ordered_tracks_can_customize_regional_order() -> None:
    video = video_track(0)
    cantonese = audio_track(1, "yue")
    catalan = audio_track(2, "cat")
    arabic = audio_track(3, "ara")
    taiwan = audio_track(4, "zh-TW")
    spanish = audio_track(5, "spa")
    english = audio_track(6, "eng")
    audio_tracks = [cantonese, catalan, arabic, taiwan, spanish, english]

    m.apply_default_flags([video], audio_tracks, [], "regional", "asia,europe,americas")

    assert english.default is True
    assert [track.id for track in m.ordered_tracks([video], audio_tracks, [], "regional", "asia,europe,americas")] == [
        0,
        6,
        1,
        4,
        5,
        2,
        3,
    ]


def test_ordered_tracks_can_use_custom_language_order() -> None:
    video = video_track(0)
    english_audio = audio_track(1, "eng")
    portuguese_audio = audio_track(2, "pt-PT")
    english_subtitle = subtitle_track(3, "eng")
    portuguese_subtitle = subtitle_track(4, "pt-PT")

    ordered = m.ordered_tracks(
        [video],
        [english_audio, portuguese_audio],
        [english_subtitle, portuguese_subtitle],
        "custom",
        "pt-PT,eng",
    )

    assert [track.id for track in ordered] == [0, 2, 1, 4, 3]


def test_parse_regional_order_accepts_aliases_and_appends_missing_regions() -> None:
    assert m.parse_regional_order("asia; middle east africa") == (
        "asia",
        "middle-east-africa",
        "europe",
        "americas",
        "oceania",
    )


def test_subtitle_regional_sort_keeps_related_languages_together() -> None:
    cantonese = subtitle_track(1, "yue")
    catalan = subtitle_track(2, "cat")
    arabic = subtitle_track(3, "ara")
    taiwan = subtitle_track(4, "zh-TW")
    spanish = subtitle_track(5, "spa")
    subtitles = [cantonese, catalan, arabic, taiwan, spanish]

    ordered = sorted(subtitles, key=lambda track: m.subtitle_sort_key(track, "regional"))

    assert [track.id for track in ordered] == [5, 2, 1, 4, 3]


def test_config_defaults(tmp_path: Path) -> None:
    config = tmp_path / "config.json"
    config.write_text(
        (
            '{"recursive": true, "output_suffix": "fixed", "detect_language_variants": false, '
            '"metadata_edit_mode": true, "audio_name_style": "language-format", '
            '"language_order_style": "regional", "regional_order": "asia;americas", '
            '"custom_language_order": "pt-PT;eng", '
            '"detect_subtitle_language_duplicates": true, '
            '"disable_track_statistics_tags": false, '
            '"audio_language_priority": "eng;pt-PT", '
            '"preserve_commentary_names": true}'
        ),
        encoding="utf-8",
    )
    defaults = m.load_config_file(config)
    assert defaults["recursive"] is True
    assert defaults["output_suffix"] == "fixed"
    assert defaults["detect_language_variants"] is False
    assert defaults["metadata_edit_mode"] == "auto"
    assert defaults["audio_name_style"] == "language-format"
    assert defaults["language_order_style"] == "regional"
    assert defaults["regional_order"] == ["asia", "americas"]
    assert defaults["custom_language_order"] == ["pt-PT", "eng"]
    assert defaults["detect_subtitle_language_duplicates"] is True
    assert defaults["disable_track_statistics_tags"] is False
    assert "audio_language_priority" not in defaults
    assert defaults["preserve_commentary_names"] is True


def test_parser_defaults_keep_commentary_ocr_enabled() -> None:
    parser = m.build_parser({})
    args = parser.parse_args([])

    assert args.auto_pgs_ocr is True
    assert args.auto_commentary_ocr is True
    assert args.detect_subtitle_language_duplicates is False
    assert not hasattr(args, "audio_language_priority")
    assert args.preserve_commentary_names is False
    assert args.disable_track_statistics_tags is True
    assert not hasattr(args, "validate_explicit_variant_ocr")


def test_parser_can_write_track_statistics_tags() -> None:
    parser = m.build_parser({})
    args = parser.parse_args(["--write-track-statistics-tags"])

    assert args.disable_track_statistics_tags is False


def test_parser_can_enable_subtitle_language_duplicate_detection() -> None:
    parser = m.build_parser({})
    args = parser.parse_args(["--detect-subtitle-language-duplicates"])

    assert args.detect_subtitle_language_duplicates is True


def test_parser_accepts_custom_language_order(monkeypatch, tmp_path: Path) -> None:
    input_file = tmp_path / "movie.mkv"
    input_file.write_bytes(b"")
    parser = m.build_parser({})
    args = parser.parse_args(
        [str(input_file), "--language-order-style", "custom", "--custom-language-order", "pt-PT,eng"]
    )
    monkeypatch.setattr(m, "require_tool", lambda *_args, **_kwargs: None)

    m.prepare_batch_run(args, None)

    assert args.language_order_style == "custom"
    assert args.custom_language_order == ("pt-PT", "eng")


def test_parser_rejects_removed_audio_language_priority_option() -> None:
    parser = m.build_parser({})

    with pytest.raises(SystemExit):
        parser.parse_args(["--audio-language-priority", "pt-PT"])


def test_config_metadata_edit_mode_accepts_off_and_only(tmp_path: Path) -> None:
    config = tmp_path / "config.json"
    config.write_text('{"metadata_edit_mode": "only"}', encoding="utf-8")
    assert m.load_config_file(config)["metadata_edit_mode"] == "only"

    config.write_text('{"metadata_edit_mode": false}', encoding="utf-8")
    assert m.load_config_file(config)["metadata_edit_mode"] == "off"


def test_config_variant_context_dirs_accepts_list_and_semicolon_text(tmp_path: Path) -> None:
    config = tmp_path / "config.json"
    config.write_text('{"variant_context_dirs": ["Season 7", "Season 8"]}', encoding="utf-8")
    defaults = m.load_config_file(config)
    assert defaults["variant_context_dirs"] == [Path("Season 7"), Path("Season 8")]

    config.write_text('{"variant_context_dirs": "Season 7;Season 8"}', encoding="utf-8")
    defaults = m.load_config_file(config)
    assert defaults["variant_context_dirs"] == [Path("Season 7"), Path("Season 8")]


def test_subtitle_language_overrides_support_multiple_languages() -> None:
    subtitles = [subtitle_track(7, "und"), subtitle_track(9, "und")]
    overrides = m.parse_subtitle_language_overrides(["spa:7", "es-419:9"])

    m.apply_subtitle_language_overrides(subtitles, overrides)

    assert subtitles[0].output_language == "spa"
    assert subtitles[0].language_name == "Spanish"
    assert subtitles[1].output_language == "es-419"
    assert subtitles[1].language_name == "Spanish (Latin American)"


def test_subtitle_language_overrides_accept_semicolon_config_text(tmp_path: Path) -> None:
    config = tmp_path / "config.json"
    config.write_text('{"subtitle_language_ids": "spa:7,8;fr-CA:9"}', encoding="utf-8")

    assert m.load_config_file(config)["subtitle_language_ids"] == ["spa:7,8", "fr-CA:9"]


def test_subtitle_language_overrides_reject_conflicts() -> None:
    try:
        m.parse_subtitle_language_overrides("spa:7;por:7")
    except m.OrganizerError as error:
        assert "conflicting language overrides" in str(error)
    else:
        raise AssertionError("Expected conflicting language overrides to fail")


def test_run_batch_returns_reports_and_events(tmp_path: Path, monkeypatch) -> None:
    input_path = tmp_path / "movie.mkv"
    input_path.write_bytes(b"")
    args = argparse.Namespace(
        path=input_path,
        output_dir=None,
        output_suffix="",
        report=False,
        report_dir=None,
        report_format="both",
        dry_run=True,
        detect_language_variants=False,
        batch_language_variant_consensus=True,
    )
    context = m.BatchRunContext(
        args=args,
        input_files=[input_path],
        source_root=None,
        forced_subtitle_ids=set(),
    )

    def fake_process_file(
        input_file,
        output_file,
        _args,
        _forced_ids,
        _consensus,
        progress_callback=None,
        cancel_callback=None,
    ):
        if progress_callback:
            progress_callback("Reading metadata", 5, 100)
            progress_callback("Preview complete", 100, 100)
        return m.file_report_data(input_file, output_file, "processed")

    monkeypatch.setattr(m, "process_file", fake_process_file)
    events: list[m.BatchRunEvent] = []

    result = m.run_batch(context, events.append)

    assert result.return_code == 0
    assert result.failures == 0
    assert result.reports[0]["status"] == "processed"
    assert [event.kind for event in events] == [
        "batch-started",
        "file-started",
        "file-progress",
        "file-progress",
        "file-finished",
        "batch-finished",
    ]
    progress_events = [event for event in events if event.kind == "file-progress"]
    assert [(event.step, event.steps) for event in progress_events] == [(5, 100), (100, 100)]


def test_process_file_verifies_mkvmerge_warning_output(tmp_path: Path, monkeypatch) -> None:
    input_path = tmp_path / "damaged-source.mkv"
    output_path = tmp_path / "recovered-output.mkv"
    input_path.write_bytes(b"source")
    video = video_track(0)
    audio = audio_track(1, "eng")

    monkeypatch.setattr(m, "load_metadata", lambda _mkvmerge, _input_path: {})
    monkeypatch.setattr(m, "build_tracks", lambda _metadata, source_index=0, source_path=None: [video, audio])

    def fake_remux(command, *_args, **_kwargs):
        output_path.write_bytes(b"valid recovered output")
        return m.subprocess.CompletedProcess(
            command,
            1,
            stdout="#GUI#warning Resyncing successful at 00:53:16.193.\n",
        )

    monkeypatch.setattr(m, "run_command_with_progress", fake_remux)
    monkeypatch.setattr(
        m,
        "verify_output_plan",
        lambda **_kwargs: {
            "status": "ok",
            "errors": [],
            "warnings": [],
            "expected_tracks": 2,
            "output_tracks": 2,
        },
    )
    args = argparse.Namespace(
        mkvmerge=Path("mkvmerge"),
        mkvextract=Path("mkvextract"),
        subtitle_language_overrides={},
        audio_delay_overrides={},
        subtitle_delay_overrides={},
        detect_language_variants=False,
        audio_name_style="auto",
        language_order_style="default",
        regional_order=None,
        custom_language_order=None,
        preferred_language="",
        preferred_audio_first=False,
        preferred_audio_default=False,
        preferred_subtitle_first=False,
        preferred_forced_subtitle_default=False,
        analyze_sub_sizes=False,
        smart_sub_detection=False,
        drop_empty_subs=False,
        detect_duplicate_tracks=False,
        detect_subtitle_language_duplicates=False,
        auto_commentary_ocr=False,
        prepare_pgs_ocr=False,
        preserve_commentary_names=False,
        disable_track_statistics_tags=True,
        explain_track_ids=set(),
        metadata_edit_mode="off",
        dry_run=False,
        overwrite=False,
        skip_existing=False,
        track_selection_overrides={},
        track_order_overrides=[],
    )

    report = m.process_file(input_path, output_path, args, forced_subtitle_ids=set())

    assert report["status"] == "processed-with-warnings"
    assert "mkvmerge completed with warnings; output track plan verified" in report["message"]
    assert "Resyncing successful at 00:53:16.193." in report["message"]
    assert not m.report_counts_as_failure(report)


def test_mkvmerge_warning_requires_nonempty_output(tmp_path: Path) -> None:
    result = m.subprocess.CompletedProcess(["mkvmerge"], 1)
    missing_output = tmp_path / "missing.mkv"
    empty_output = tmp_path / "empty.mkv"
    empty_output.write_bytes(b"")

    assert not m.mkvmerge_result_is_usable(result, missing_output)
    assert not m.mkvmerge_result_is_usable(result, empty_output)


def test_merged_inputs_report_verified_mkvmerge_warning_without_error(tmp_path: Path, monkeypatch) -> None:
    first_input = tmp_path / "damaged-main.mkv"
    second_input = tmp_path / "extra-audio.mka"
    output_path = tmp_path / "merged-output.mkv"
    first_input.write_bytes(b"main")
    second_input.write_bytes(b"audio")

    monkeypatch.setattr(m, "load_metadata", lambda _mkvmerge, _input_path: {})

    def fake_tracks(_metadata, source_index=0, source_path=None):
        tracks = [video_track(0), audio_track(1, "eng")] if source_index == 0 else [audio_track(1, "por")]
        for track in tracks:
            track.source_index = source_index
            track.source_path = str(source_path or "")
            track.source_name = Path(source_path).name if source_path else ""
        return tracks

    monkeypatch.setattr(m, "build_tracks", fake_tracks)

    def fake_merge(command, *_args, **_kwargs):
        output_path.write_bytes(b"valid recovered merge")
        return m.subprocess.CompletedProcess(
            command,
            1,
            stdout="Warning: The last timestamp before the error was 00:53:14.066.\n",
        )

    monkeypatch.setattr(m, "run_command_with_progress", fake_merge)
    monkeypatch.setattr(
        m,
        "verify_output_plan",
        lambda **_kwargs: {
            "status": "ok",
            "errors": [],
            "warnings": [],
            "expected_tracks": 3,
            "output_tracks": 3,
        },
    )
    args = argparse.Namespace(
        mkvmerge=Path("mkvmerge"),
        mkvextract=Path("mkvextract"),
        subtitle_language_overrides={},
        audio_delay_overrides={},
        subtitle_delay_overrides={},
        detect_language_variants=False,
        audio_name_style="auto",
        language_order_style="default",
        regional_order=None,
        custom_language_order=None,
        preferred_language="",
        preferred_audio_first=False,
        preferred_audio_default=False,
        preferred_subtitle_first=False,
        preferred_forced_subtitle_default=False,
        analyze_sub_sizes=False,
        smart_sub_detection=False,
        drop_empty_subs=False,
        detect_duplicate_tracks=False,
        detect_subtitle_language_duplicates=False,
        auto_commentary_ocr=False,
        prepare_pgs_ocr=False,
        preserve_commentary_names=False,
        disable_track_statistics_tags=True,
        explain_track_ids=set(),
        metadata_edit_mode="off",
        dry_run=False,
        overwrite=False,
        skip_existing=False,
        track_selection_overrides={},
        track_order_overrides=[],
    )

    report = m.process_merged_inputs(
        [first_input, second_input],
        output_path,
        args,
        forced_subtitle_ids=set(),
    )

    assert report["status"] == "processed-with-warnings"
    assert "merged 2 sources; mkvmerge completed with warnings" in report["message"]
    assert "00:53:14.066" in report["message"]
    assert not m.report_counts_as_failure(report)


def test_process_file_with_language_variants_does_not_need_batch_inputs(tmp_path: Path, monkeypatch) -> None:
    input_path = tmp_path / "movie.mkv"
    output_path = tmp_path / "out.mkv"
    input_path.write_bytes(b"")
    video = video_track(0)
    audio = audio_track(1, "eng")

    monkeypatch.setattr(m, "load_metadata", lambda _mkvmerge, _input_path: {})
    monkeypatch.setattr(m, "build_tracks", lambda _metadata, source_index=0, source_path=None: [video, audio])
    monkeypatch.setattr(m, "ensure_pgs_ocr_cache", lambda **_kwargs: None)
    monkeypatch.setattr(m, "attach_cached_ocr_text", lambda *_args: None)
    monkeypatch.setattr(m, "detect_language_variants", lambda *_args: None)

    args = argparse.Namespace(
        mkvmerge=Path("mkvmerge"),
        mkvextract=Path("mkvextract"),
        subtitle_language_overrides={},
        audio_delay_overrides={},
        subtitle_delay_overrides={},
        detect_language_variants=True,
        audio_name_style="auto",
        language_order_style="default",
        regional_order=None,
        analyze_sub_sizes=False,
        smart_sub_detection=True,
        drop_empty_subs=True,
        detect_duplicate_tracks=True,
        auto_commentary_ocr=True,
        prepare_pgs_ocr=False,
        ocr_cache_dir=None,
        pgs_ocr_command=[],
        auto_pgs_ocr=True,
        seconv=None,
        subtitle_edit=None,
        tesseract=None,
        tessdata_dirs=[],
        pgs_ocr_language="auto",
        pgs_ocr_timeout_seconds=1,
        allow_subtitle_edit_legacy_ocr=False,
        auto_download_tessdata=False,
        tessdata_model="best",
        force_pgs_ocr=False,
        explain_track_ids=set(),
        metadata_edit_mode="off",
        dry_run=True,
        overwrite=False,
        skip_existing=False,
        track_selection_overrides={},
    )

    progress_events: list[tuple[str, int, int]] = []
    report = m.process_file(
        input_path,
        output_path,
        args,
        forced_subtitle_ids=set(),
        progress_callback=lambda message, step, steps: progress_events.append((message, step, steps)),
    )

    assert report["status"] == "dry-run"
    indeterminate_messages = {
        message for message, _step, steps in progress_events
        if steps == 0
    }
    assert "Reading metadata" in indeterminate_messages
    assert "Preparing OCR cache" in indeterminate_messages
    assert "Detecting language variants" in indeterminate_messages
    assert progress_events[-1] == ("Preview complete", 100, 100)


def test_run_batch_emits_indeterminate_language_context_progress(tmp_path: Path, monkeypatch) -> None:
    first = tmp_path / "first.mkv"
    second = tmp_path / "second.mkv"
    first.write_bytes(b"")
    second.write_bytes(b"")
    args = argparse.Namespace(
        path=first,
        output_dir=None,
        output_suffix="",
        report=False,
        report_dir=None,
        report_format="both",
        dry_run=True,
        detect_language_variants=True,
        batch_language_variant_consensus=True,
    )
    context = m.BatchRunContext(
        args=args,
        input_files=[first, second],
        source_root=None,
        forced_subtitle_ids=set(),
    )

    def fake_consensus(input_files, _args, progress_callback=None, cancel_callback=None):
        assert cancel_callback is not None
        if progress_callback:
            progress_callback("Analyzing language context: first.mkv (1/2)", 1, len(input_files))
        return {}

    def fake_process_file(
        input_file,
        output_file,
        _args,
        _forced_ids,
        _consensus,
        progress_callback=None,
        cancel_callback=None,
    ):
        if progress_callback:
            progress_callback("Preview complete", 100, 100)
        return m.file_report_data(input_file, output_file, "dry-run")

    monkeypatch.setattr(m, "collect_batch_language_variant_consensus", fake_consensus)
    monkeypatch.setattr(m, "collect_sibling_metadata_variant_consensus", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(m, "process_file", fake_process_file)
    events: list[m.BatchRunEvent] = []

    result = m.run_batch(context, events.append, cancel_callback=lambda: False)

    assert result.return_code == 0
    context_event = next(event for event in events if event.kind == "batch-progress")
    assert context_event.message == "Analyzing language context: first.mkv (1/2)"
    assert (context_event.index, context_event.total) == (1, 2)
    assert (context_event.step, context_event.steps) == (0, 0)


def test_run_batch_merge_inputs_uses_single_report(tmp_path: Path, monkeypatch) -> None:
    first = tmp_path / "main.mkv"
    second = tmp_path / "extra.mkv"
    first.write_bytes(b"")
    second.write_bytes(b"")
    args = argparse.Namespace(
        path=first,
        output_dir=None,
        output_suffix="",
        report=False,
        report_dir=None,
        report_format="both",
        dry_run=True,
        merge_inputs=True,
        detect_language_variants=False,
        batch_language_variant_consensus=True,
    )
    context = m.BatchRunContext(
        args=args,
        input_files=[first, second],
        source_root=None,
        forced_subtitle_ids=set(),
    )

    def fake_process_merged_inputs(
        input_files,
        output_file,
        _args,
        _forced_ids,
        _consensus,
        progress_callback=None,
        cancel_callback=None,
    ):
        if progress_callback:
            progress_callback("Preview complete", 100, 100)
        return m.file_report_data(input_files[0], output_file, "dry-run", input_paths=input_files)

    monkeypatch.setattr(m, "process_merged_inputs", fake_process_merged_inputs)
    events: list[m.BatchRunEvent] = []

    result = m.run_batch(context, events.append)

    assert result.failures == 0
    assert len(result.reports) == 1
    assert result.reports[0]["inputs"] == [str(first), str(second)]
    assert result.reports[0]["output"].endswith("main.merged.mkv")
    assert [event.kind for event in events] == [
        "batch-started",
        "file-started",
        "file-progress",
        "file-finished",
        "batch-finished",
    ]


def test_run_batch_can_be_cancelled(tmp_path: Path, monkeypatch) -> None:
    input_path = tmp_path / "movie.mkv"
    input_path.write_bytes(b"")
    args = argparse.Namespace(
        path=input_path,
        output_dir=None,
        output_suffix="",
        report=False,
        report_dir=None,
        report_format="both",
        dry_run=False,
        detect_language_variants=False,
        batch_language_variant_consensus=True,
    )
    context = m.BatchRunContext(
        args=args,
        input_files=[input_path],
        source_root=None,
        forced_subtitle_ids=set(),
    )

    def fake_process_file(*_args, **_kwargs):
        raise m.OrganizerCancelled("stop")

    monkeypatch.setattr(m, "process_file", fake_process_file)
    events: list[m.BatchRunEvent] = []

    result = m.run_batch(context, events.append)

    assert result.cancelled is True
    assert result.return_code == 130
    assert result.reports[0]["status"] == "cancelled"
    assert [event.kind for event in events][-2:] == ["file-cancelled", "batch-cancelled"]


def test_normalize_ocr_output_moves_from_work_dir(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    work_dir = tmp_path / "work"
    cache_dir.mkdir()
    work_dir.mkdir()
    sup_path = cache_dir / "movie.track_3.sup"
    expected_srt = cache_dir / "movie.track_3.srt"
    stray_srt = work_dir / "movie.track_3.srt"
    stray_srt.write_text("hello", encoding="utf-8")

    assert m.normalize_ocr_output(cache_dir, sup_path, expected_srt, work_dir)
    assert expected_srt.read_text(encoding="utf-8") == "hello"
    assert not stray_srt.exists()


def test_bare_language_next_to_a_regional_variant_becomes_the_other_variant() -> None:
    brazilian = audio_track(1, "pt-BR")
    portuguese = audio_track(2, "pt")
    portuguese_description = audio_track(3, "por", original_name="Audio Description")
    latin_spanish = audio_track(4, "es-419")
    spanish = audio_track(5, "es")
    french = audio_track(6, "fr")  # no French variant in the file: unchanged
    for track in (brazilian, portuguese, portuguese_description, latin_spanish, spanish, french):
        track.output_language = m.normalize_language_code(track.language)
    other_file = audio_track(7, "pt")
    other_file.source_index = 1
    other_file.output_language = "por"

    changed = m.apply_counterpart_language_variants(
        [brazilian, portuguese, portuguese_description, latin_spanish, spanish, french, other_file]
    )

    assert {track.id for track in changed} == {2, 3, 5}
    assert portuguese.output_language == "pt-PT"
    assert portuguese.language_name == m.language_display_name("pt-PT")
    assert portuguese_description.output_language == "pt-PT"
    assert spanish.output_language == "es-ES"
    assert french.output_language == "fre"
    assert brazilian.output_language == "pt-BR"
    assert other_file.output_language == "por"


def test_subtitles_are_left_to_the_subtitle_variant_checks() -> None:
    latin = subtitle_track(4, "es-419")
    latin.original_name = "Spanish (Latin American)"
    sing_along = subtitle_track(7, "spa")
    sing_along.original_name = "Spanish (Sing-Along)"
    french = subtitle_track(3, "fre")

    assert m.apply_counterpart_language_variants([latin, sing_along, french]) == []
    assert sing_along.output_language == "spa"


def test_variant_named_only_in_the_track_name_still_counts_for_audio() -> None:
    brazilian = audio_track(1, "pt-BR", original_name="Portuguese (Brazil)")
    portuguese = audio_track(2, "pt", original_name="Portuguese")
    for track in (brazilian, portuguese):
        track.output_language = m.normalize_language_code(track.language)

    m.apply_counterpart_language_variants([brazilian, portuguese])

    assert portuguese.output_language == "pt-PT"


def test_bare_language_is_left_alone_when_both_variants_exist() -> None:
    tracks = [audio_track(1, "pt-BR"), audio_track(2, "pt-PT"), audio_track(3, "pt")]
    for track in tracks:
        track.output_language = m.normalize_language_code(track.language)

    assert m.apply_counterpart_language_variants(tracks) == []
    assert tracks[2].output_language == "por"


def test_regional_language_order_is_the_default() -> None:
    args = m.build_parser({}).parse_args([])

    assert args.language_order_style == "regional"
