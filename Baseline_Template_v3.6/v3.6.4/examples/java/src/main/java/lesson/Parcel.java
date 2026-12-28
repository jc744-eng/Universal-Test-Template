package lesson;

/** Fee in cents for a positive weight in grams. */
public final class Parcel {
    private Parcel() {}

    public static int fee(int grams) {
        if (grams <= 0) {
            throw new IllegalArgumentException("Weight must be positive");
        }
        if (grams > 500) {
            return 800;
        }
        return 500;
    }
}
