import logging
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.contrib.auth.models import User, UserManager
from django.contrib.auth.base_user import AbstractBaseUser
from .models import UserRecentPassword, encrypt_password

logger = logging.getLogger(__name__)

_patches_installed = False

def install_password_tracking_patches():
    global _patches_installed
    if _patches_installed:
        return
    _patches_installed = True

    # 1. Patch UserManager._create_user_object to capture password on create_user
    _orig_create_user_object = UserManager._create_user_object

    def _custom_create_user_object(self, username, email, password, **extra_fields):
        user = _orig_create_user_object(self, username, email, password, **extra_fields)
        if password:
            user._raw_password_to_track = password
        return user

    UserManager._create_user_object = _custom_create_user_object

    # 2. Patch AbstractBaseUser.set_password to capture password on set_password
    _orig_set_password = AbstractBaseUser.set_password

    def _custom_set_password(self, raw_password):
        _orig_set_password(self, raw_password)
        if raw_password:
            self._raw_password_to_track = raw_password
            if self.pk:
                try:
                    UserRecentPassword.objects.update_or_create(
                        user=self,
                        defaults={'encrypted_password': encrypt_password(raw_password)}
                    )
                except Exception as e:
                    logger.warning(f"Failed to update recent password in set_password: {e}")

    AbstractBaseUser.set_password = _custom_set_password


@receiver(post_save, sender=User)
def on_user_saved_track_password(sender, instance, created, **kwargs):
    raw_pwd = getattr(instance, '_raw_password_to_track', None)
    if raw_pwd:
        try:
            UserRecentPassword.objects.update_or_create(
                user=instance,
                defaults={'encrypted_password': encrypt_password(raw_pwd)}
            )
            # Clear the temporary attribute
            instance._raw_password_to_track = None
        except Exception as e:
            logger.warning(f"Failed to save recent password in post_save: {e}")
