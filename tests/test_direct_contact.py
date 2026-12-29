import pytest
from plugins.premium import normalize_owner_url, premium_contact_url, plan_keyboard
from plugins.start import menu


def test_owner_url_normalization_accepts_public_username_only():
    assert normalize_owner_url('https://t.me/owner_username') == 'https://t.me/owner_username'
    assert normalize_owner_url('https://www.t.me/Owner_123') == 'https://t.me/Owner_123'
    for value in ('http://t.me/owner_username', 'https://t.me/owner_username?x=1',
                  'https://t.me/+privateinvite', 'https://evil.example/owner_username',
                  'https://t.me/four', 'https://t.me/user/name'):
        assert normalize_owner_url(value) is None


def test_premium_contact_links_prefill_exact_owner_messages():
    assert premium_contact_url('https://t.me/owner_username', 'pro') == 'https://t.me/owner_username?text=give%20pro'
    assert premium_contact_url('https://t.me/owner_username', 'pro_max') == 'https://t.me/owner_username?text=give%20pro%20max'
    assert premium_contact_url(None, 'pro') is None
    assert premium_contact_url('https://t.me/owner_username', 'free') is None
    keyboard = plan_keyboard('https://t.me/owner_username')
    buttons = [button for row in keyboard.inline_keyboard for button in row]
    links = {button.text: button.url for button in buttons if button.url}
    assert links == {'PRO': 'https://t.me/owner_username?text=give%20pro', 'PRO MAX': 'https://t.me/owner_username?text=give%20pro%20max'}
    assert plan_keyboard(None) is None


@pytest.mark.parametrize('language', ['en', 'ml', 'ta', 'hi'])
def test_each_supported_menu_only_shows_group_help_and_about(language):
    markup = menu(language, 'https://t.me/examplebot?startgroup=true')
    assert markup.inline_keyboard
    buttons = [button for row in markup.inline_keyboard for button in row]
    data = {button.callback_data for button in buttons if button.callback_data}
    assert data == {'user:help', 'user:about'}
    assert len(buttons) == 3
    assert buttons[0].url == 'https://t.me/examplebot?startgroup=true'
