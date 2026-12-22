All components have a `user` representing the current logged in user, or `None` in case the user is anonymous.  Its type is the type argument of `HtmxComponent`; with no type argument it is `AbstractBaseUser | None`.  To enforce the component requires a logged-in user, pass your user model as the type argument -- usually once, in a base component:

```python
from djhtmx.component import HtmxComponent

class BaseComponent(HtmxComponent[User], public=False):
    pass


class Counter(BaseComponent):
    _template_name = "Counter.html"
    counter: int = 0

    def inc(self, amount: int = 1):
        self.counter += amount
        # `self.user` is typed `User` here, never `None`.
```

That type argument *is* the login requirement, and djhtmx enforces it: building the component without a logged-in user raises `djhtmx.exceptions.LoginRequired` before any handler or render runs, and each of the two paths that build components turns it into a trip to the login page instead of an HTTP 500.

The type argument decides what happens then:

- `HtmxComponent[User]` -- the component refuses to exist, and the visitor lands on the login page.
- `HtmxComponent[User | None]` -- the component is built with `user` set to `None`, so it renders for a visitor with no usable session instead of holding a user it must not act as.

`djhtmx.component.is_usable_user` is that question as a function, if your application needs to ask it too.

Components that read no user at all, or that still make sense to a viewer whose session died, opt out by leaving out the type argument or by passing `User | None`.

Declaring the field instead (`user: Annotated[User, Field(exclude=True)]`) is deprecated: it still works, but it warns when the class is created.  A field that makes optional a user its base requires raises `TypeError`.

Use `djhtmx.component.requires_logged_user(SomeComponent)` to assert in your own tests which components require a login and which deliberately don't.
