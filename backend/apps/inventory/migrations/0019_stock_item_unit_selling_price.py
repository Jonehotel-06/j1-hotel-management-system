from django.core.validators import MinValueValidator
from django.db import migrations, models
from decimal import Decimal


class Migration(migrations.Migration):
    dependencies = [("inventory", "0018_stock_location_operational_role")]
    operations = [
        migrations.AddField(
            model_name="stockitem", name="unit_selling_price",
            field=models.DecimalField(blank=True, null=True, max_digits=12, decimal_places=2,
                                      validators=[MinValueValidator(Decimal("0"))]),
        ),
    ]
