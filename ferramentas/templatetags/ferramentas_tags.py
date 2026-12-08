
from django import template

register = template.Library()


@register.filter
def mascarar_ip(ip):
    if not ip:
        return ''
    ip = str(ip)
    if ':' in ip:
        return ':'.join(ip.split(':')[:2]) + ':xxxx'
    p = ip.split('.')
    return f'{p[0]}.{p[1]}.xxx.xxx' if len(p) == 4 else 'xxx'
