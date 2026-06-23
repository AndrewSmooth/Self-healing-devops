package com.example;

public class Calculator {
    private final MathUtils utils = new MathUtils();

    public int add(int a, int b) {
        return a + b;
    }

    public int square(int x) {
        return utils.multiply(x, x)
    }
}
