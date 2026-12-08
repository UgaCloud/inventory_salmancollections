from django.core.exceptions import ValidationError
from django.db import models


class BlendRecipe(models.Model):
    """
    A house blend: a named mix sold often (e.g. "Night Out 6 ml" = 4 ml Dior
    + 2 ml CK One in a 6 ml bottle). Picking it on Record Sale fills in the
    blend; staff can still change the amounts for that sale.
    """
    name = models.CharField(max_length=100, unique=True)
    bottle = models.ForeignKey('app.Product', on_delete=models.PROTECT, related_name='blend_recipes',
                               limit_choices_to={'blend_capacity__isnull': False})
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name

    @property
    def total_quantity(self):
        return sum(item.quantity for item in self.items.all())


class BlendRecipeItem(models.Model):
    recipe = models.ForeignKey(BlendRecipe, on_delete=models.CASCADE, related_name='items')
    product = models.ForeignKey('app.Product', on_delete=models.PROTECT, related_name='blend_recipe_items')
    quantity = models.PositiveIntegerField(help_text='In the product\'s base unit (e.g. ml)')

    class Meta:
        unique_together = ('recipe', 'product')

    def clean(self):
        if self.product_id and self.product.blend_capacity:
            raise ValidationError({'product': 'A blend bottle cannot be an ingredient.'})
        if self.quantity is not None and self.quantity < 1:
            raise ValidationError({'quantity': 'Enter at least 1.'})

    def __str__(self):
        return f"{self.quantity} {self.product.name}"
