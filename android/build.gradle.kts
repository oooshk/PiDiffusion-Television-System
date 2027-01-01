// Versions are pinned rather than floating: this is built by a CI runner that
// gets re-imaged constantly, and an APK that silently stops building six
// months from now is worse than one pinned to something slightly old.
plugins {
    id("com.android.application") version "8.7.3" apply false
    id("org.jetbrains.kotlin.android") version "2.0.21" apply false
}
