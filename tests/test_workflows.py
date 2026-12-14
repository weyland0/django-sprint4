"""Check authorization boundaries and complete authentication workflows."""
import re
from datetime import timedelta
from email import policy
from email.parser import BytesParser

import pytest
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from blog.models import Comment, Post

pytestmark = pytest.mark.django_db


@pytest.fixture
def own_post(user, published_category):
    return Post.objects.create(
        author=user,
        category=published_category,
        title='Проверка публикации',
        text='Текст публикации',
        pub_date=timezone.now() - timedelta(days=1),
    )


def test_delete_requires_post(user_client, own_post, user):
    comment = Comment.objects.create(post=own_post, author=user, text='Ответ')
    for url in (
        reverse('blog:delete_post', args=[own_post.pk]),
        reverse('blog:delete_comment', args=[own_post.pk, comment.pk]),
    ):
        response = user_client.get(url)
        assert response.status_code == 200
        assert '<form method="post"' in response.content.decode()
        assert Post.objects.filter(pk=own_post.pk).exists()
        assert Comment.objects.filter(pk=comment.pk).exists()


@pytest.mark.parametrize('action', ['edit_comment', 'delete_comment'])
@pytest.mark.parametrize('method', ['get', 'post'])
def test_comment_must_belong_to_post(
    user_client, own_post, user, action, method
):
    other_post = Post.objects.create(
        author=user, category=own_post.category, title='Другая запись',
        text='Текст', pub_date=own_post.pub_date,
    )
    comment = Comment.objects.create(post=own_post, author=user, text='Ответ')
    url = reverse(f'blog:{action}', args=[other_post.pk, comment.pk])
    response = getattr(user_client, method)(url, {'text': 'Подмена'})
    assert response.status_code == 404
    comment.refresh_from_db()
    assert comment.text == 'Ответ'


@pytest.mark.parametrize('hidden_by', ['date', 'post', 'category'])
def test_cannot_comment_on_hidden_post(
    another_user_client, own_post, hidden_by
):
    if hidden_by == 'date':
        own_post.pub_date = timezone.now() + timedelta(days=1)
    elif hidden_by == 'post':
        own_post.is_published = False
    else:
        own_post.category.is_published = False
        own_post.category.save()
    own_post.save()
    response = another_user_client.post(
        reverse('blog:add_comment', args=[own_post.pk]), {'text': 'Ответ'}
    )
    assert response.status_code == 404
    assert not own_post.comments.exists()


def test_ignore_forged_author_and_account_permissions(
    user_client, user, another_user, published_category
):
    response = user_client.post(reverse('blog:create_post'), {
        'title': 'Публикация', 'text': 'Текст',
        'pub_date': timezone.now().isoformat(),
        'category': published_category.pk,
        'author': another_user.pk, 'is_published': True,
    })
    assert response.status_code == 302
    post = Post.objects.get()
    assert post.author == user
    assert post.is_published

    response = user_client.post(reverse('blog:add_comment', args=[post.pk]), {
        'text': 'Ответ', 'author': another_user.pk, 'post': 999999,
    })
    assert response.status_code == 302
    comment = Comment.objects.get()
    assert comment.author == user
    assert comment.post == post

    response = user_client.post(reverse('blog:edit_profile'), {
        'username': 'updated_username', 'email': 'updated@example.com',
        'first_name': 'Имя', 'last_name': 'Фамилия',
        'is_staff': True, 'is_superuser': True,
    })
    assert response.url == reverse('blog:profile', args=['updated_username'])
    user.refresh_from_db()
    assert user.get_full_name() == 'Имя Фамилия'
    assert user.email == 'updated@example.com'
    assert not user.is_staff
    assert not user.is_superuser


def test_invalid_comment_preserves_input(user_client, own_post):
    response = user_client.post(
        reverse('blog:add_comment', args=[own_post.pk]), {'text': '   '}
    )
    assert response.status_code == 200
    assert response.context['form'].errors
    assert not own_post.comments.exists()


def test_csrf_failure_uses_custom_page(own_post):
    client = Client(enforce_csrf_checks=True)
    response = client.post(reverse('blog:add_comment', args=[own_post.pk]), {
        'text': 'Без токена',
    })
    assert response.status_code == 403
    assert 'pages/403csrf.html' in [t.name for t in response.templates]
    assert not own_post.comments.exists()


def test_registration_login_password_change_and_logout(client):
    password = 'Strong-test-password-8439'
    response = client.post(reverse('registration'), {
        'username': 'new_user', 'password1': password, 'password2': password,
    })
    assert response.url == reverse('login')
    user = get_user_model().objects.get(username='new_user')
    assert user.check_password(password)
    response = client.post(reverse('login'), {
        'username': user.username, 'password': password,
    })
    assert response.url == reverse('blog:index')
    new_password = 'Changed-test-password-9647'
    response = client.post(reverse('password_change'), {
        'old_password': password,
        'new_password1': new_password, 'new_password2': new_password,
    })
    assert response.url == reverse('password_change_done')
    user.refresh_from_db()
    assert user.check_password(new_password)
    assert client.get(reverse('blog:edit_profile')).status_code == 200
    response = client.post(reverse('logout'))
    assert response.status_code == 200
    assert client.get(reverse('blog:edit_profile')).status_code == 302


def test_password_reset_writes_email_and_accepts_token(
    client, user, settings, tmp_path
):
    settings.EMAIL_BACKEND = 'django.core.mail.backends.filebased.EmailBackend'
    settings.EMAIL_FILE_PATH = tmp_path
    user.email = 'reader@example.com'
    user.set_password('Original-test-password-8439')
    user.save()
    response = client.post(reverse('password_reset'), {'email': user.email})
    assert response.url == reverse('password_reset_done')
    files = list(tmp_path.iterdir())
    assert len(files) == 1
    message = BytesParser(policy=policy.default).parsebytes(files[0].read_bytes())
    assert message['To'] == user.email
    link = re.search(r'http://testserver(/auth/reset/\S+)', message.get_content())
    assert link
    response = client.get(link.group(1), follow=True)
    assert response.status_code == 200
    assert response.context['validlink']
    new_password = 'Recovered-test-password-7649'
    response = client.post(response.request['PATH_INFO'], {
        'new_password1': new_password, 'new_password2': new_password,
    })
    assert response.url == reverse('password_reset_complete')
    user.refresh_from_db()
    assert user.check_password(new_password)
    assert client.login(username=user.username, password=new_password)


def test_deleted_category_does_not_break_author_pages(
    own_post, user_client, another_user_client, unlogged_client
):
    category_url = reverse('blog:category_posts', args=[own_post.category.slug])
    own_post.category.delete()
    own_post.refresh_from_db()
    assert own_post.category is None
    profile_url = reverse('blog:profile', args=[own_post.author.username])
    detail_url = reverse('blog:post_detail', args=[own_post.pk])
    for url in (profile_url, detail_url):
        response = user_client.get(url)
        assert response.status_code == 200
        content = response.content.decode()
        assert own_post.title in content
        assert 'Без категории' in content
        assert category_url not in content
    for visitor in (another_user_client, unlogged_client):
        assert visitor.get(detail_url).status_code == 404
        response = visitor.get(profile_url)
        assert response.status_code == 200
        assert own_post.title not in response.content.decode()


def test_author_can_toggle_publication(
    user_client, another_user_client, user, published_category
):
    data = {
        'title': 'Черновик', 'text': 'Текст черновика',
        'pub_date': (timezone.now() - timedelta(days=1)).isoformat(),
        'category': published_category.pk,
    }
    response = user_client.post(reverse('blog:create_post'), data)
    assert response.url == reverse('blog:profile', args=[user.username])
    post = Post.objects.get()
    assert not post.is_published
    detail_url = reverse('blog:post_detail', args=[post.pk])
    edit_url = reverse('blog:edit_post', args=[post.pk])
    assert user_client.get(detail_url).status_code == 200
    assert another_user_client.get(detail_url).status_code == 404

    data['is_published'] = True
    response = user_client.post(edit_url, data)
    assert response.url == detail_url
    post.refresh_from_db()
    assert post.is_published
    assert another_user_client.get(detail_url).status_code == 200

    data.pop('is_published')
    response = user_client.post(edit_url, data)
    assert response.url == detail_url
    post.refresh_from_db()
    assert not post.is_published
    assert another_user_client.get(detail_url).status_code == 404


def test_comment_admin_available_to_staff(client, user, own_post):
    user.is_staff = True
    user.is_superuser = True
    user.save()
    client.force_login(user)
    comment = Comment.objects.create(post=own_post, author=user, text='Ответ')
    response = client.get(reverse('admin:blog_comment_changelist'))
    assert response.status_code == 200
    assert comment.text in response.content.decode()
