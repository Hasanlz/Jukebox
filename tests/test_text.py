from jukebox.text import clean_album, clean_title, normalize, similarity


def test_non_latin_titles_with_digits_are_not_collapsed_to_the_digits():
    assert normalize("東京 2020") != normalize("大阪 2020")
    assert similarity("東京 2020", "大阪 2020") < 1.0
    assert "東京" in normalize("東京 2020")
    assert normalize("سورة 2") != normalize("2")
    assert normalize("سورة 2") != normalize("آية 2")
    assert similarity("سورة 2", "آية 2") < 1.0
    assert normalize("Привет 2020") != normalize("Пока 2020")
    assert similarity("Привет 2020", "Пока 2020") < 1.0


def test_latin_normalization_still_folds_accents_and_punctuation():
    assert normalize("Café & Bar!") == "cafe and bar"
    assert normalize("808s & Heartbreak") == "808s and heartbreak"


def test_album_noise_keywords_need_word_boundaries():
    for album in ("Album (Ghost)", "Album (Lost)", "Album (Cost)", "Album (Host)"):
        assert clean_album(album) == album
    assert clean_album("Album (OST)") == "Album"
    assert clean_album("Album (Hi-Res)") == "Album"


def test_title_noise_keywords_need_word_boundaries():
    assert clean_title("Song - Credit") == "Song - Credit"
    assert clean_title("Song - Edited") == "Song"
    assert clean_title("Song - Radio Edit") == "Song"
    assert clean_title("Hey You - 2011 Remastered Version") == "Hey You"
