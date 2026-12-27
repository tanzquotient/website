from django.core.exceptions import ValidationError
from django.db.models import BooleanField, CharField, DateTimeField, FileField, Model

from payment.models.choices import FinanceFileType
from tq_website.storages import FinanceStorage


class FinanceFile(Model):
    name = CharField(max_length=200, unique=True)
    file = FileField(storage=FinanceStorage())
    type = CharField(
        max_length=32,
        choices=FinanceFileType.CHOICES,
        default=FinanceFileType.ZKB_CSV,
    )
    processed = BooleanField(default=False)
    created_at = DateTimeField(auto_now_add=True)

    def clean(self) -> None:
        super().clean()
        if self.type != FinanceFileType.ZKB_CSV or self.processed or not self.file:
            return

        from payment.parser import ZkbCsvParser

        content = self.file.read()
        self.file.seek(0)
        try:
            missing = ZkbCsvParser.missing_columns(content)
        except UnicodeDecodeError:
            raise ValidationError(
                {"file": "The file is not a UTF-8 CSV file."}
            ) from None
        if missing:
            raise ValidationError(
                {"file": f"Not a ZKB CSV export, missing: {', '.join(missing)}"}
            )

    def save(self, *args, **kwargs) -> None:
        super().save(*args, **kwargs)
        if self.type == FinanceFileType.ZKB_CSV and not self.processed:
            from payment.parser import ZkbCsvParser
            from tq_website.tasks import match_payments

            ZkbCsvParser.parse_files_and_save_payments()
            # match payments immediately and after 2hrs to
            # allow for manual matching in between
            match_payments.apply_async(kwargs={"send_reminders": False})
            match_payments.apply_async(kwargs={"send_reminders": True}, countdown=3600)

    def __str__(self) -> str:
        return self.name

    class Meta:
        ordering = ["-created_at"]
