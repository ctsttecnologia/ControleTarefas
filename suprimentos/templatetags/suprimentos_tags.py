
# suprimentos/templatetags/suprimentos_tags.py
from django import template
register = template.Library()

@register.simple_tag
def get_post(post, prefixo, pk):
    return post.get(f"{prefixo}{pk}", "") if post else ""